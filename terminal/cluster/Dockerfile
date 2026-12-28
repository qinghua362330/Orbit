# Named volumes are native to the selected Docker daemon; no control host binds.
FROM debian:trixie-slim@sha256:faa19aad47c2bab02ff384beff2e98af8a452d6a089015a639b502e123d48979
RUN apt-get -o Acquire::Retries=3 update \
 && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
    ca-certificates git python3 python3-jsonschema python3-referencing chromium fonts-liberation \
 && rm -rf /var/lib/apt/lists/* \
 && groupadd -g 32271 slot && useradd -m -d /home/slot -u 32271 -g slot -s /bin/sh slot \
 && install -d -m 700 -o slot -g slot /home/slot/.local/bin /home/slot/workspace \
 && chown slot:slot /home/slot/.local && chmod 700 /home/slot /home/slot/.local
ENV LANG=C.UTF-8 HOME=/home/slot PATH=/home/slot/.local/bin:/usr/local/bin:/usr/bin:/bin DISABLE_AUTOUPDATER=1 CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1
COPY slot/archive.py slot/attach.py slot/bridge.py slot/browserlogin.py slot/contracts.py \
     slot/gateway.py slot/deepseek_check.py slot/media.py slot/meter.py slot/mock_model.py slot/official.py \
     slot/admission.py slot/privacy.py slot/quota.py slot/resident.py \
     slot/openai_compat.py slot/openai_input.py slot/openai_web.py slot/proxyenv.py slot/proxy_bridge.py slot/signin_browser.py \
     slot/runtime.py slot/schema.py slot/terminal.py slot/turn_options.py slot/kin-terminal-guest /opt/orbit/
COPY cluster/guest.py /usr/local/bin/orbit-guest
COPY --chown=slot:slot slot/claude /home/slot/.local/bin/claude
RUN chmod 755 /usr/local/bin/orbit-guest /opt/orbit /opt/orbit/kin-terminal-guest \
 && chmod 644 /opt/orbit/*.py && chmod 500 /home/slot/.local/bin/claude \
 && test -x /usr/bin/chromium \
 && python3 -IB -c 'import sys;sys.path.insert(0,"/opt/orbit");import gateway,attach,official,jsonschema,referencing;assert official.CLI_PLATFORM=="linux-x64"'
LABEL vm2api.terminal.cluster="1"
WORKDIR /home/slot
USER 32271:32271
ENTRYPOINT ["/usr/local/bin/orbit-guest"]
