from flask import Blueprint, abort, g, url_for, redirect, flash, current_app
from util.db import db_pool
from util.wrapper import login_required
from flask import request, session
from util import checks
import re

bp = Blueprint('api', __name__, url_prefix='/api')

@bp.before_request
@login_required
def login_req():
    pass


@bp.post('/check/<action>')
def check_player(action):
    if g.is_admin or request.headers.get('X-Check') != session.get('check_id') or not session.get('check_id'):
        abort(403)
    if not request.is_json or not 0 < (request.content_length or 0) <= 1024:
        abort(400)
    flags = checks.active() & checks.POLL
    if not flags:
        return '', 204
    if action == 'next':
        return checks.issue(flags) or {}
    if action != 'report':
        abort(404)
    data = request.get_json()
    if not isinstance(data, dict) or type(data.get('round')) is not int or not 0 < data['round'] < 2**63:
        abort(400)
    fp = data.get('fingerprint') if 'fingerprint' in flags else None
    if fp is not None and (not isinstance(fp, str) or not re.fullmatch('[a-f0-9]{32}', fp)):
        abort(400)
    probes = data.get('probes') if 'network' in flags else None
    if probes is not None and (not isinstance(probes, list) or len(probes) != len(checks.PROBE_SITES) or
                               any(x not in ('verified', 'timeout', 'failed', 'interrupted') for x in probes)):
        abort(400)
    if not checks.receive(flags, data['round'], fp, probes):
        return '', 409
    return '', 204

@bp.route('/launch_instance/<int:pid>')
def launch_instance(pid):
    uid = g.user['id']

    with db_pool.connection() as conn:
        problem_info = conn.execute('SELECT * FROM problem WHERE id = %s', [pid]).fetchone()
        latest_info = conn.execute('SELECT * FROM instance WHERE user_id = %s AND problem_id = %s ORDER BY request_time DESC LIMIT 1', [uid, pid]).fetchone()
        user_current_container_count = conn.execute("SELECT COUNT(*) as cnt FROM instance WHERE user_id = %s AND status = 'running'", [uid]).fetchone()['cnt']

    container_limit = int(current_app.config['PLAYER_MAX_CONTAINER_NUM'])
    if user_current_container_count >= container_limit:
        flash(f'You can only have {container_limit} running containers.', 'warning')
        return redirect(url_for('problem.show_problem_detail', pid=pid))

    if not problem_info:
        abort(418)
    
    if problem_info['instance_type'] != 'private':
        abort(418)
    
    if not problem_info['is_visible'] and not g.user['is_admin']:
        abort(418)

    if latest_info:
        if latest_info['status'] in ['pending', 'running']:
            flash('Instance is running.', 'warning')
            return redirect(url_for('problem.show_problem_detail', pid=pid))

    with db_pool.connection() as conn:
        conn.execute("INSERT INTO instance(user_id, problem_id, status) VALUES (%s, %s, 'pending')", [uid, pid])

    return redirect(url_for('problem.show_problem_detail', pid=pid))

@bp.route('/destroy_instance/<int:pid>')
def destroy_instance(pid):
    uid = g.user['id']

    with db_pool.connection() as conn:
        latest_info = conn.execute('SELECT * FROM instance WHERE user_id = %s AND problem_id = %s ORDER BY request_time DESC LIMIT 1', [uid, pid]).fetchone()

    if not latest_info:
        abort(418)

    if latest_info['status'] != 'running':
        return redirect(url_for('problem.show_problem_detail', pid=pid))

    with db_pool.connection() as conn:
        conn.execute("UPDATE instance SET end_time = current_timestamp(0) WHERE id = %s", [latest_info['id']])

    return redirect(url_for('problem.show_problem_detail', pid=pid))

@bp.route('/get_instance_status/<int:pid>', methods = ["POST"])
def get_instance_status(pid):
    uid = g.user['id']

    with db_pool.connection() as conn:
        latest_info = conn.execute('SELECT * FROM instance WHERE user_id = %s AND problem_id = %s ORDER BY request_time DESC LIMIT 1', [uid, pid]).fetchone()

    if not latest_info:
        abort(418)

    return {"status": latest_info["status"]}

@bp.route('/extend_instance_time/<int:pid>', methods = ["GET"])
def extend_instance_time(pid):
    uid = g.user['id']

    with db_pool.connection() as conn:
        instance_id = conn.execute("SELECT id FROM instance WHERE user_id = %s AND problem_id = %s AND status = 'running'", [uid, pid]).fetchone()['id']

    if not instance_id:
        abort(418)

    with db_pool.connection() as conn:
        conn.execute("UPDATE instance SET end_time = end_time + INTERVAL '1 hour' WHERE id = %s", [instance_id])

    return redirect(url_for('problem.show_problem_detail', pid=pid))
