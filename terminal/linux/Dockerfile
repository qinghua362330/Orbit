# Context: terminal/ with a Linux x86_64 build of kin-terminal-guest in slot/.
# The official CLI is checked at launch and is never baked into the image.
FROM debian:trixie-slim@sha256:faa19aad47c2bab02ff384beff2e98af8a452d6a089015a639b502e123d48979
RUN apt-get -o Acquire::Retries=3 update \
 && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends ca-certificates python3 python3-jsonschema python3-referencing chromium fonts-liberation git \
 && rm -rf /var/lib/apt/lists/*
RUN groupadd -g 32271 slot && useradd -m -d /home/slot -u 32271 -g slot -s /bin/sh slot \
 && install -d -m 700 -o slot -g slot /run/cc-slot /home/slot/.local/bin /home/slot/workspace
ENV LANG=C.UTF-8 HOME=/home/slot PATH=/home/slot/.local/bin:/usr/local/bin:/usr/bin:/bin DISABLE_AUTOUPDATER=1 CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1
COPY slot/archive.py slot/attach.py slot/bridge.py slot/browserlogin.py slot/contracts.py \
     slot/gateway.py slot/deepseek_check.py slot/media.py slot/meter.py slot/mock_model.py slot/official.py \
     slot/admission.py slot/privacy.py slot/quota.py slot/resident.py \
     slot/openai_compat.py slot/openai_input.py slot/openai_web.py slot/proxyenv.py slot/proxy_bridge.py slot/signin_browser.py \
     slot/runtime.py slot/schema.py slot/terminal.py slot/turn_options.py slot/kin-terminal-guest linux/guest.py /opt/terminal/
RUN chmod 755 /opt/terminal && chmod 644 /opt/terminal/*.py && chmod 755 /opt/terminal/kin-terminal-guest \
 && test -x /usr/bin/chromium \
 && python3 -IB -c 'import sys;sys.path.insert(0,"/opt/terminal");import gateway,attach,guest,contracts,referencing,jsonschema;assert guest.CLI_PLATFORM=="linux-x64";assert open("/opt/terminal/kin-terminal-guest","rb").read(20)[18:20]==b"\x3e\x00"'
LABEL vm2api.terminal.guest="1"
WORKDIR /home/slot
USER slot
HEALTHCHECK --interval=25s --timeout=4s --start-period=10s --retries=3 CMD ["python3","-IB","/opt/terminal/guest.py","health"]
ENTRYPOINT ["/usr/bin/python3","-I","-B","-u","/opt/terminal/guest.py"]
