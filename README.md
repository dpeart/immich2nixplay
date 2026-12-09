# immich2nixplay

Watches Immich albums and emails new photos to Nixplay frames.

- One or more Immich albums per frame; a photo in two albums reaches both frames.
- Photos are resized (default 1920 px, JPEG) to save Nixplay storage.
- Videos are skipped.
- `state.json` records what each frame has been sent, so nothing is sent twice,
  and it is saved after every email.
- `backfill: false` (default): photos already in an album the first time the
  service sees it are recorded as sent without emailing them. This also applies
  when you add a new album to an existing frame.

## Files

| File | Purpose |
|------|---------|
| `immich2nixplay.py` | The service |
| `config/config.example.yaml` | Copy to `config/config.yaml` and edit |
| `.env.example` | Copy to `.env`; holds the Immich API key and SMTP password |
| `docker-compose.yml` | Local test: service + Mailpit fake mail server |
| `Dockerfile` | Container image |
| `unraid/immich2nixplay.xml` | Unraid Docker template |

## Commands

```bash
python immich2nixplay.py --config config/config.yaml --list-albums   # find album IDs
python immich2nixplay.py --config config/config.yaml --dry-run       # show what would be sent
python immich2nixplay.py --config config/config.yaml --once          # one pass, then exit
python immich2nixplay.py --config config/config.yaml                 # run forever
```

Add `-v` for debug logging.

## Immich API key

Immich -> Account Settings -> API Keys -> New API Key. Grant:
`album.read`, `asset.read`, `asset.view` (plus `asset.download` if you set `source: original`).

## Resetting a frame

Stop the service, delete that frame's entry from `config/state.json`, start it again.
With `backfill: true` it will resend that frame's whole album (still limited by `max_per_run` per pass).

## Docker image

GitHub Actions ([.github/workflows/docker.yml](.github/workflows/docker.yml)) builds the image
on every push to `main` and publishes it as `ghcr.io/dpeart/immich2nixplay:latest`.
Pushing a tag such as `v1.0.0` also publishes `:1.0.0`.

## Deploying to Unraid

1. Put `config.yaml` (and `state.json`, if you already have one) in
   `/mnt/user/appdata/immich2nixplay/`, then on the Unraid console:
   ```bash
   chown -R 99:100 /mnt/user/appdata/immich2nixplay
   wget -O /boot/config/plugins/dockerMan/templates-user/my-immich2nixplay.xml \
     https://raw.githubusercontent.com/dpeart/immich2nixplay/main/unraid/immich2nixplay.xml
   ```
   (If the repository is private, copy `unraid/immich2nixplay.xml` there by hand instead.)
2. Docker tab -> Add Container -> Template: `immich2nixplay`. Fill in the Immich API key and
   SMTP password, then Apply.
3. Check the container's log: it should say `state at /config/state.json` and start checking.

Copy `state.json` along with the config when moving from another machine; without it, frames with
`backfill: true` resend their whole album. Run only one copy of the service per `state.json`.

**Updating:** push changes to `main`, wait for the build to finish (GitHub -> Actions), then on
Unraid's Docker tab click *Check for Updates* and *apply update*.
