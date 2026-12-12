FROM docker.io/gitea/act_runner:0.6.1

RUN apk add --no-cache \
      bash \
      buildah \
      ca-certificates \
      curl \
      fuse-overlayfs \
      git \
      jq \
      shadow-uidmap \
      tini \
 && adduser -D -u 1000 -h /data runner \
 && echo "runner:100000:65536" >> /etc/subuid \
 && echo "runner:100000:65536" >> /etc/subgid \
 && mkdir -p /data /data/.local/share/containers /etc/act_runner /tmp/act \
 && chown -R 1000:1000 /data /etc/act_runner /tmp/act

COPY --chown=1000:1000 config.yaml /etc/act_runner/config.yaml
COPY --chown=1000:1000 entrypoint.sh /usr/local/bin/runner-entrypoint.sh
RUN chmod 0755 /usr/local/bin/runner-entrypoint.sh

USER 1000:1000
WORKDIR /data
ENV HOME=/data \
    STORAGE_DRIVER=vfs \
    BUILDAH_ISOLATION=chroot

ENTRYPOINT ["/sbin/tini", "--", "/usr/local/bin/runner-entrypoint.sh"]
