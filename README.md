# tooloo-danger-room

> **Ephemeral CI Sandbox** — TooLoo AI Swarm Validation Layer

This private repository is the Danger Room in the TooLoo Tri-Repo Architecture.

## How it works

1. **TooLoo Swarm** generates code for a target client repository.
2. **Repo Agent** pushes the generated payload to a  branch here.
3. **GitHub Actions** runs lint + tests on the payload.
4. **DangerRoomWatchdog** polls this repo via the GitHub Actions API.
5. **On green** → Repo Agent uses the Git-Mind Protocol to inject the code into the real client repo via the GitHub Trees API (no local clone).
6. **On red** → Watchdog downloads logs, diagnoses with Gemini CoT, and emits a Fix Spec back to the swarm.

## Directory structure



## Configuration

Set in :


> ⚠️ Never commit real source code here. All branches are ephemeral.
