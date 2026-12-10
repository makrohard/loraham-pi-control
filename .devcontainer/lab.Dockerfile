# The published lab image (.github/workflows/lab-image.yml): the base image of .devcontainer/Dockerfile with this
# checkout copied in and oncreate.sh run once, so every stack is built in the image and a Codespace starts ready.
# The ENV lines are devcontainer.json's containerEnv (tests/repo/test_devcontainer_image.py keeps them equal), plus
# ~/.local/bin on PATH for the lab's own commands. The pip cache goes in the same layer: it has no use in the image.
ARG BASE
FROM ${BASE}
ENV LHPC_SYSTEM_PROVIDER=lhpc_testlab.provider:build \
    LHPC_TESTLAB=1 \
    LHPC_BOOT_ID_FILE=/home/lhpclab/loraham-pi-control/state/testlab/host/boot_id \
    LHPC_FW_PATH_PREFIX=/home/lhpclab/loraham-pi-control/state/testlab/host \
    LHPC_ACCEPTANCE=1 \
    LHPC_BROWSER=1 \
    DISPLAY=:99 \
    LHPC_QEMU_MIN_FREE_INODES=0 \
    PATH=/home/lhpclab/.local/bin:$PATH
COPY --chown=lhpclab:lhpclab . /workspaces/loraham-pi-control
WORKDIR /workspaces/loraham-pi-control
RUN bash .devcontainer/oncreate.sh && rm -rf /home/lhpclab/.cache/pip
LABEL org.opencontainers.image.source=https://github.com/makrohard/loraham-pi-control
