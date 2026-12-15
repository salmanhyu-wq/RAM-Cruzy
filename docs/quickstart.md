# RAM Cruzy for Apple Silicon

See which local AI jobs are using your Mac's unified memory. Let new requests wait for active work to finish. The menu bar app supports English and Korean.

[한국어 안내](../README.md)

![A detected MLX conversion and estimated Ollama activity hold one queued job in the English Control Center](outside-en.png)

The screenshot uses test data. The orange waveform marks an estimate. The shield marks a recognized command.

## Open the app

On an Apple Silicon Mac running macOS 14 or later, install Apple's Command Line Tools. In the project folder, run the following command.

```sh
./빌드.command
```

If signing fails with `resource fork, Finder information`, a sync service may have added metadata to the app. Build a fresh copy in a local folder outside the synced directory.

Open **Control Center → External jobs**. Detection works without Python. Change the language in **Settings → App Language**, quit completely and reopen to apply it.

RAM Cruzy samples local servers, recognized commands and changes in CPU and memory use. It can briefly hold new connected work when an unregistered app's memory use jumps during computation. A spike alone stops holding jobs eight seconds after the last surge. **Ignore this run** excludes a single estimate. Independent apps can still start together, and short jobs can be missed.

## Queue a pair of direct commands

Use Python 3.11 or newer. If a local relay is already running, keep that instance. Otherwise run the following in a separate terminal from the project folder.

```sh
python3 -m venv .venv
.venv/bin/python -m pip install aiohttp
.venv/bin/python -B 연결/splash_gate.py
```

Enable **Settings → Memory Fit**. Check for **Queue enabled** in Control Center. In a second terminal, run both jobs from the project folder. Neither requires a model.

```sh
python3 연결/ram_lease.py --owner A --ram-gb 0 -- sh -c 'echo A-start && sleep 3 && echo A-done' &
python3 연결/ram_lease.py --owner B --ram-gb 0 -- sh -c 'echo B-start && sleep 3 && echo B-done' &
wait
```

The first job to get the lease finishes before the other starts. Replace the command after `--` with a foreground worker and set `--ram-gb` to its estimated memory requirement. The lease renews during work. On exit the client releases it. The default queue timeout is 30 minutes. If the client cannot confirm its turn, the command does not start.

For API tools, use **Copy Connection Address** instead. Keep the backend on its own port. Sending a request through the same relay from inside a leased command can make it wait on itself.

The relay binds to loopback. Use a short, non-sensitive owner label. The external job detector does not save command lines or prompts. Usage statistics are stored separately on the Mac.

## Test without a model

```sh
./빌드.command --build-only
AIRAM_PYTHON="$PWD/.venv/bin/python" ./검증/외부작업.command --bridge
```

The checks use disposable local listeners, synthetic memory readings and short-lived processes. They cover detection, queueing, simultaneous clients, stale leases, nested jobs, cleanup after failure and a disconnected relay.
