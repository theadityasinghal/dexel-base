# Lavalink v4 Audio Node for Dexel Base

This directory contains the production-ready Docker Compose and Lavalink configuration for powering Dexel's music subsystem.

## Features
- Lavalink v4 with native HTTP/2
- Preconfigured `youtube-plugin` (v1.18.2) for reliable YouTube playback
- Preconfigured `lavasrc-plugin` (v4.8.3) for SoundCloud and URL resolution
- Full filter pipeline: Volume, Equalizer, Timescale, Rotation, LowPass, Distortion

## Starting the Node

```bash
docker compose up -d
```

Check status:
```bash
docker compose logs -f
```

The node will bind to `http://127.0.0.1:2333` with password `youshallnotpass`, matching the defaults in `.env.example`.
