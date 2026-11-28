FROM debian:bookworm-slim@sha256:3783cc01769c7b2b1b83a5c5ad96c815348e28ed7da68e2e3687004faa906251 AS desktop
RUN apt-get update && apt-get install -y --no-install-recommends \
    xvfb x11vnc fluxbox xterm xdotool wmctrl x11-utils imagemagick novnc \
    python3 python3-aiohttp dbus-x11 xdg-utils xdg-desktop-portal-gtk \
    fonts-liberation fonts-dejavu-core adwaita-icon-theme ca-certificates curl git pcmanfm firefox-esr gnome-themes-extra \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --gid 1000 dream \
    && useradd --uid 1000 --gid 1000 --create-home --shell /bin/bash dream \
    && mkdir -p /home/dream/work /opt/dream-computer \
    && chown -R 1000:1000 /home/dream
# Managed browser policy, root-owned: the desktop user cannot change it. It hides
# the start-up banner about --no-sandbox (the flag and the reason for it are
# unchanged; see README) and, in Brave, turns off usage analytics and its notice.
RUN mkdir -p /etc/brave/policies/managed /etc/chromium/policies/managed \
    && printf '%s\n' '{"CommandLineFlagSecurityWarningsEnabled": false, "BraveP3AEnabled": false}' \
       > /etc/brave/policies/managed/dream-computer.json \
    && printf '%s\n' '{"CommandLineFlagSecurityWarningsEnabled": false}' \
       > /etc/chromium/policies/managed/dream-computer.json
COPY --chmod=644 desktop.style /opt/dream-computer/desktop.style
COPY --chmod=644 gateway.py page_browser.py protected_browser.py setup-desktop.py maximize-browser.py wallpaper.jpg /opt/dream-computer/
COPY --chmod=755 start.sh launch-browser.sh launch-firefox.sh setup-desktop.sh /opt/dream-computer/
COPY --chmod=644 RAKAZO-LICENSE /opt/dream-computer/RAKAZO-LICENSE
ENV HOME=/home/dream DISPLAY=:1 LANG=C.UTF-8
WORKDIR /home/dream/work
USER 1000:1000
EXPOSE 8080
CMD ["/opt/dream-computer/start.sh"]

FROM desktop AS chromium
USER root
RUN apt-get update && apt-get install -y --no-install-recommends chromium \
    && rm -rf /var/lib/apt/lists/*
ENV DREAM_COMPUTER_BROWSER=chromium
USER 1000:1000

# Default build: Brave keeps the existing CDP automation contract.
FROM desktop AS brave
USER root
ARG BRAVE_VERSION=1.97.59
RUN curl -fsSLo /usr/share/keyrings/brave-browser-archive-keyring.gpg \
      https://brave-browser-apt-release.s3.brave.com/brave-browser-archive-keyring.gpg \
    && printf '%s\n' \
      'deb [arch=amd64,arm64 signed-by=/usr/share/keyrings/brave-browser-archive-keyring.gpg] https://brave-browser-apt-release.s3.brave.com/ stable main' \
      > /etc/apt/sources.list.d/brave-browser-release.list \
    && apt-get update \
    && apt-get install -y --no-install-recommends "brave-browser=${BRAVE_VERSION}" \
    && rm -rf /var/lib/apt/lists/*
ENV DREAM_COMPUTER_BROWSER=brave
USER 1000:1000

