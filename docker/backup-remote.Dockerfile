FROM postgres:16-alpine
RUN apk add --no-cache rsync openssh-client
