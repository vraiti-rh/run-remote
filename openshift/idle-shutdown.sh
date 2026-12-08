#!/usr/bin/env bash
# The pod's entrypoint, standing in for the AMI's PAM ssh-session-hook.sh:
# exits (ending the pod, as `shutdown -h now` terminates an instance) once
# no ssh session has existed for 15 minutes. Sessions arrive through
# `oc exec ... sshd -i`, not a listening port, so they're counted as sshd
# processes rather than established connections to :22.
IDLE_LIMIT=900
idle=0
while sleep 60; do
    if pgrep sshd > /dev/null; then
        idle=0
    else
        idle=$((idle + 60))
        if (( idle >= IDLE_LIMIT )); then
            exit 0
        fi
    fi
done
