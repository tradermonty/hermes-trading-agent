# Monty Trading Research (web app)

A phone-friendly web app that runs next to Hermes on your own machine: a research chat, today's market, a library of
reports and skill results, and weekly summaries written from the chat. Research only: nothing here can place an
order, and no broker key is ever given to the agent.

```bash
export OPENCODE_API_KEY=...      # chat model; or sign in to OpenCode once
web-demo/run.sh                  # http://127.0.0.1:8766
```

Setup, phone access, keeping it running, settings and limits: [docs/13-web-app.md](../docs/13-web-app.md)
(日本語: [docs/13-web-app.ja.md](../docs/13-web-app.ja.md)).

`tools/` holds the scripts that recorded the demo video in `docs/media/`, from a second copy of the app with its own
data folder and ports.
