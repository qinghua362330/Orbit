# Build context is terminal/. No slot, host profile or runtime key is copied.
# The prewarm target needs only this Dockerfile.
ARG BASE=debian:trixie-slim@sha256:faa19aad47c2bab02ff384beff2e98af8a452d6a089015a639b502e123d48979
FROM ${BASE} AS guest-base
RUN test "$(dpkg --print-architecture)" = amd64 \
 && apt-get -o Acquire::Retries=3 update \
 && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
      linux-image-cloud-amd64 initramfs-tools systemd-sysv udev dbus kmod iproute2 \
      openssh-server ca-certificates e2fsprogs git python3 python3-jsonschema python3-referencing chromium fonts-liberation \
 && rm -rf /var/lib/apt/lists/* /var/cache/apt/archives/* /etc/ssh/ssh_host_* \
 && groupadd -g 32271 slot \
 && useradd -m -d /home/slot -u 32271 -g slot -s /bin/sh slot \
 && install -d -m 700 -o slot -g slot /home/slot/.local/bin /home/slot/workspace \
 && chown slot:slot /home/slot/.local \
 && chmod 700 /home/slot /home/slot/.local \
 && install -d -m 755 /opt/orbit /usr/local/lib/orbit /etc/systemd/system/multi-user.target.wants \
 && test -s /boot/vmlinuz-*-amd64 && test -s /boot/initrd.img-*-amd64

FROM ${BASE} AS runner-base
RUN test "$(dpkg --print-architecture)" = amd64 \
 && apt-get -o Acquire::Retries=3 update \
 && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
      qemu-system-x86 qemu-utils openssh-client python3 \
 && rm -rf /var/lib/apt/lists/* /var/cache/apt/archives/* \
 && groupadd -g 32272 orbit-vmm \
 && useradd -r -M -u 32272 -g orbit-vmm -s /usr/sbin/nologin orbit-vmm \
 && install -d -m 755 /opt/orbit /vm

FROM runner-base AS prewarm
RUN apt-get -o Acquire::Retries=3 update \
 && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends e2fsprogs \
 && rm -rf /var/lib/apt/lists/* /var/cache/apt/archives/*
COPY --from=guest-base /etc/debian_version /tmp/guest-debian-version

FROM guest-base AS guest
COPY slot/archive.py slot/attach.py slot/bridge.py slot/browserlogin.py slot/contracts.py \
     slot/gateway.py slot/deepseek_check.py slot/media.py slot/meter.py slot/mock_model.py slot/official.py \
     slot/admission.py slot/privacy.py slot/quota.py slot/resident.py \
     slot/openai_compat.py slot/openai_input.py slot/openai_web.py slot/proxyenv.py slot/proxy_bridge.py slot/signin_browser.py \
     slot/runtime.py slot/schema.py slot/terminal.py slot/turn_options.py slot/kin-terminal-guest \
     /opt/orbit/
COPY kvm/guest-init kvm/guest-command.py kvm/sshd_config /usr/local/lib/orbit/
COPY kvm/orbit-sshd.service /etc/systemd/system/
RUN chmod 755 /opt/orbit /opt/orbit/kin-terminal-guest \
 && chmod 644 /opt/orbit/*.py /usr/local/lib/orbit/* /etc/systemd/system/orbit-sshd.service \
 && usermod -p '*' slot \
 && systemctl mask ssh.service ssh.socket serial-getty@ttyS0.service getty@tty1.service \
 && ln -s ../orbit-sshd.service /etc/systemd/system/multi-user.target.wants/orbit-sshd.service \
 && install -d /etc/systemd/logind.conf.d /run/sshd \
 && printf '[Login]\nHandlePowerKey=poweroff\nInhibitDelayMaxSec=3\n' >/etc/systemd/logind.conf.d/orbit.conf \
 && test -x /usr/bin/chromium \
 && test -x /usr/lib/systemd/system-generators/systemd-fstab-generator \
 && dpkg --compare-versions "$(dpkg-query -W -f='${Version}' systemd)" ge 254 \
 && python3 -IB -c 'import sys;sys.path.insert(0,"/opt/orbit");import gateway,attach,official,contracts,referencing,jsonschema;assert official.CLI_PLATFORM=="linux-x64";assert open("/opt/orbit/kin-terminal-guest","rb").read(20)[18:20]==b"\x3e\x00"' \
 && grep -Eq '^CONFIG_FW_CFG_SYSFS=[ym]$' /boot/config-*-amd64 \
 && grep -Eq '^CONFIG_VIRTIO_BLK=[ym]$' /boot/config-*-amd64 \
 && grep -Eq '^CONFIG_VIRTIO_NET=[ym]$' /boot/config-*-amd64 \
 && grep -Eq '^CONFIG_ACPI_BUTTON=[ym]$' /boot/config-*-amd64 \
 && cp /boot/vmlinuz-*-amd64 /boot/orbit-kernel \
 && cp /boot/initrd.img-*-amd64 /boot/orbit-initrd
COPY --chown=32271:32271 slot/claude /home/slot/.local/bin/claude
RUN chmod 500 /home/slot/.local/bin/claude \
 && setpriv --reuid=32271 --regid=32271 --clear-groups /usr/bin/python3 -IB -c 'import sys;sys.path.insert(0,"/opt/orbit");import official;official.OfficialCLI().check()'

FROM prewarm AS disk
COPY --from=guest / /guest/
# Existing slots retain their own root disks. Only this application directory
# follows the runner release, mounted read-only before the guest SSH service.
RUN truncate -s 16M /app.ext4 \
 && mkfs.ext4 -q -F -m 0 -O ^has_journal -L orbit-app -d /guest/opt/orbit /app.ext4 \
 && e2fsck -fn /app.ext4
RUN rm -rf /guest/boot/* /guest/etc/ssh/ssh_host_* /guest/var/lib/systemd/random-seed \
           /guest/var/lib/dbus/machine-id /guest/etc/resolv.conf /guest/etc/hostname \
           /guest/etc/hosts /guest/etc/machine-id /guest/var/log/* \
 && touch /guest/etc/machine-id \
 && ln -s /etc/machine-id /guest/var/lib/dbus/machine-id \
 && printf 'orbit\n' >/guest/etc/hostname \
 && printf '127.0.0.1 localhost orbit\n::1 localhost\n' >/guest/etc/hosts \
 && printf 'nameserver 10.0.2.3\n' >/guest/etc/resolv.conf \
 && printf '/dev/vda / ext4 defaults,noatime 0 1\n' >/guest/etc/fstab \
 && test "$(du -sm /guest | cut -f1)" -lt 2650 \
 && truncate -s 3G /tmp/orbit.raw \
 && mkfs.ext4 -q -F -m 1 -L orbit -d /guest /tmp/orbit.raw \
 && qemu-img convert -f raw -O qcow2 -c -o compression_type=zstd /tmp/orbit.raw /base.qcow2 \
 && qemu-img check -f qcow2 /base.qcow2 \
 && rm /tmp/orbit.raw

FROM runner-base AS runner
COPY --from=disk /base.qcow2 /opt/orbit/base.qcow2
COPY --from=guest /boot/orbit-kernel /opt/orbit/kernel
COPY --from=guest /boot/orbit-initrd /opt/orbit/initrd
COPY --from=disk --chmod=0444 /app.ext4 /opt/orbit/app.ext4
COPY --chmod=0444 slot/proxy_bridge.py /opt/orbit/slot/proxy_bridge.py
COPY kvm/runner.py /usr/local/bin/orbit-guest
RUN chmod 0555 /usr/local/bin/orbit-guest \
 && chmod 0555 /opt/orbit/slot \
 && chmod 0444 /opt/orbit/base.qcow2 /opt/orbit/kernel /opt/orbit/initrd \
 && setpriv --reuid=32272 --regid=32272 --clear-groups python3 -IB -c 'import ast, sys; sys.path.insert(0,"/opt/orbit"); import slot.proxy_bridge; ast.parse(open("/usr/local/bin/orbit-guest").read())' \
 && qemu-system-x86_64 -accel help | grep -x kvm \
 && qemu-system-x86_64 -netdev help | grep -x user
LABEL vm2api.terminal.kvm="1"
ENTRYPOINT ["/usr/local/bin/orbit-guest"]
