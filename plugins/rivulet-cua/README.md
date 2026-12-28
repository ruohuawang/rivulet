# Rivulet CUA for DeepSeek Harness

Windows integration for Rivulet 1.0.0 and DeepSeek Harness 0.4.0-rc.1.
The target DSH source revision is a27af8b2726eccfcbdbffc1c79b5100248bb81bc.

Install the complete Rivulet Windows application folder. The plugin checks
that the executable reports version 1.0.0. It looks for RIVULET_EXE first,
then the absolute executable path in %LOCALAPPDATA%\Rivulet\dsh-bridge.json,
then %LOCALAPPDATA%\Rivulet\app\Rivulet.exe. Example configuration

    {"executable":"C:\\apps\\Rivulet\\Rivulet.exe"}

Install the bundle with

    dsh plugin --profile web add C:\path\to\rivulet-cua-1.0.0.tgz

The bundle is listed and enabled in the web profile's Plugins page. Start
    dsh web
and select a vision-capable model in a conversation. Use /cua <task> in that
conversation or enter a task in Desktop Assistant. The most recent /cua
conversation's model is used for subsequent desktop tasks. Before the first
/cua invocation the bridge uses the last listed DSH agent's model, if available.

The bridge uses an authenticated loopback endpoint. Screenshots are admitted
through DSH's attachment store and may be retained under its storage policy.
DSH and its selected model provider must remain available. The plugin reuses
the normal Rivulet workspace and restarts an idle daemon to connect the bridge.
It refuses to replace a daemon with an active task. Stop or finish the task
before enabling the bundle. Disable the bundle before using a different local
model. A busy daemon is not forcibly stopped during plugin cleanup.

An already running DSH host may retain the previous plugin until it restarts.
Finish active desktop tasks before restarting DSH.
