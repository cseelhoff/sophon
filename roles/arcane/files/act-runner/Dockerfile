FROM docker.io/gitea/act_runner:0.6.1

RUN apk add --no-cache \
      bash \
      ca-certificates \
      curl \
      git \
      jq \
      nodejs \
      openssh-client \
      python3 \
      py3-yaml \
      tini \
 && adduser -D -u 1000 -h /data runner \
 && mkdir -p /data /etc/act_runner /tmp/act \
 && chown -R 1000:1000 /data /etc/act_runner /tmp/act

COPY --chown=1000:1000 config.yaml /etc/act_runner/config.yaml
COPY --chown=1000:1000 entrypoint.sh /usr/local/bin/runner-entrypoint.sh
RUN chmod 0755 /usr/local/bin/runner-entrypoint.sh

USER 1000:1000
WORKDIR /data
ENV HOME=/data

ENTRYPOINT ["/sbin/tini", "--", "/usr/local/bin/runner-entrypoint.sh"]
