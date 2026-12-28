FROM golang:1.26-bookworm AS build
WORKDIR /src
COPY go.mod go.sum ./
ARG GOPROXY=https://goproxy.cn,https://proxy.golang.org,direct
RUN go mod download
COPY *.go ./
RUN CGO_ENABLED=0 go build -trimpath -o /gateway .

FROM scratch
COPY --from=build /etc/ssl/certs/ca-certificates.crt /etc/ssl/certs/
COPY --from=build /gateway /gateway
COPY providers.json /providers.json
EXPOSE 11453
ENTRYPOINT ["/gateway"]
