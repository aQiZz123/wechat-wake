# Debian + Xvfb + Openbox + D-Bus + AT-SPI + noVNC。
# 官方 Linux 微信不打进镜像，首次启动时从腾讯官方 CDN 下载并解压运行（不修改客户端）。
FROM debian:bookworm-slim

ENV DEBIAN_FRONTEND=noninteractive \
    LANG=zh_CN.UTF-8 LC_ALL=zh_CN.UTF-8 \
    DISPLAY=:99 RESOLUTION=1280x1600 HOME=/home/wechat \
    QT_ACCESSIBILITY=1 GTK_MODULES=gail:atk-bridge NO_AT_BRIDGE=0

# apt 源默认走阿里云镜像（国内服务器 deb.debian.org 极慢）；海外可 --build-arg APT_MIRROR=deb.debian.org
ARG APT_MIRROR=mirrors.aliyun.com
RUN sed -i "s|deb.debian.org|${APT_MIRROR}|g; s|security.debian.org|${APT_MIRROR}|g" /etc/apt/sources.list.d/debian.sources 2>/dev/null; \
    sed -i "s|deb.debian.org|${APT_MIRROR}|g; s|security.debian.org|${APT_MIRROR}|g" /etc/apt/sources.list 2>/dev/null; \
    apt-get update && apt-get install -y --no-install-recommends \
      ca-certificates curl locales tzdata procps psmisc gosu \
      xvfb x11vnc xdotool wmctrl novnc websockify openbox dbus-x11 x11-utils \
      at-spi2-core python3 python3-pyatspi python3-gi gir1.2-atspi-2.0 \
      fonts-noto-cjk fonts-noto-color-emoji fontconfig \
      libnss3 libatk1.0-0 libatk-bridge2.0-0 libcups2 libdrm2 \
      libxkbcommon0 libxcomposite1 libxdamage1 libxfixes3 libxrandr2 \
      libgbm1 libasound2 libpango-1.0-0 libcairo2 libgtk-3-0 \
      libx11-xcb1 libxcb-dri3-0 libxshmfence1 libgl1 libegl1 \
      libxkbcommon-x11-0 libxcb-cursor0 libxcb-icccm4 libxcb-image0 \
      libxcb-keysyms1 libxcb-randr0 libxcb-render-util0 libxcb-xinerama0 \
      libxcb-xkb1 libxcb-shape0 libfontconfig1 libdbus-1-3 \
      libpulse0 libsecret-1-0 libnotify4 libayatana-appindicator3-1 libatomic1 \
    && sed -i 's/^# *zh_CN.UTF-8 UTF-8/zh_CN.UTF-8 UTF-8/' /etc/locale.gen \
    && locale-gen zh_CN.UTF-8 && fc-cache -f \
    && rm -rf /var/lib/apt/lists/* \
    && useradd -m -u 1000 -s /bin/bash wechat \
    && mkdir -p /home/wechat /opt/wechat-cache /run/user/1000 /opt/prototype \
    && chown -R wechat:wechat /home/wechat /opt/wechat-cache /run/user/1000

COPY atspi_common.py atspi_live.py probe.py watcher.py /opt/prototype/
COPY entrypoint.sh /usr/local/bin/entrypoint.sh
RUN chmod 755 /usr/local/bin/entrypoint.sh && chmod -R a+rX /opt/prototype

EXPOSE 6080
ENTRYPOINT ["/usr/local/bin/entrypoint.sh"]
