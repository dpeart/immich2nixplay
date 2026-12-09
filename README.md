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
| `docker-compose.yml` | Local test: builds from source, plus Mailpit fake mail server (for real use see [Deploying with Docker Compose](#deploying-with-docker-compose)) |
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

## Deploying with Docker Compose

For any Docker host. This uses the published image; the `docker-compose.yml` in this repo is
only for local testing (it builds from source and adds Mailpit).

1. Make a folder with this layout:
   ```
   immich2nixplay/
   ├── docker-compose.yml
   ├── .env                  # from .env.example
   └── config/
       ├── config.yaml       # from config/config.example.yaml
       └── state.json        # only if moving from another machine
   ```
2. `docker-compose.yml`:
   ```yaml
   services:
     immich2nixplay:
       image: ghcr.io/dpeart/immich2nixplay:latest
       container_name: immich2nixplay
       restart: unless-stopped
       env_file: .env          # IMMICH_API_KEY, SMTP_PASSWORD
       environment:
         TZ: America/New_York  # log timestamps
       volumes:
         - ./config:/config    # config.yaml and state.json
   ```
3. Set `smtp` in `config/config.yaml` to your real mail server, then:
   ```bash
   docker compose run --rm immich2nixplay --list-albums   # find album IDs
   docker compose run --rm immich2nixplay --dry-run       # check what would be sent
   docker compose up -d                                   # start
   docker compose logs -f                                 # watch the log
   ```

**Updating:** `docker compose pull && docker compose up -d`.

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
