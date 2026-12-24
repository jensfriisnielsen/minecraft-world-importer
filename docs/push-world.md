# Pushing a single-player / LAN world to the server

The examples use the kilenflex deployment (bucket `kilenflex-push`). The
server side is `services.mcctl.server.import`, see [server.md](server.md).

A player can upload a world they started on their own machine. They don't need
cluster access. The upload goes through an S3 bucket:

```
player: mcctl push SAVE_DIR  ──►  s3://kilenflex-push/incoming/<id>.tar.gz + <id>.json
server:  mcctl-import.service (mcctl import --watch 60)
           verify ─► mc-world-<name> (TYPE/VERSION pinned) ─► PVC job unpacks worlds/<name>/<name>
admin:   mcctl switch <name>
```

The server never switches to a pushed world by itself. It only imports it.

## For players (macOS)

1. Install mcctl, either way:

   ```sh
   nix profile install github:jensfriisnielsen/minecraft-world-importer
   # or, without Nix:
   uv tool install "git+https://github.com/jensfriisnielsen/minecraft-world-importer.git"
   ```

2. Unlock the upload token that ships with mcctl. Ask an admin for the passphrase.

   ```sh
   mcctl login
   ```

   This writes `~/.config/mcctl/push.json` (mode 0600).

3. Find your worlds. This looks where the official launcher and Prism,
   Modrinth, CurseForge, ATLauncher, GDLauncher, MultiMC and PolyMC keep saves
   on macOS, Windows and Linux. It prints a ready-made `mcctl push` line for
   each world it can push, and says why for the ones it can't (modded, open,
   too large):

   ```sh
   mcctl saves                       # or: mcctl scan
   mcctl saves ~/somewhere/instances # a launcher folder it doesn't know
   ```

4. Quit the world in Minecraft (back to the title screen), then push it:

   ```sh
   mcctl push ~/Library/Application\ Support/minecraft/saves/"My World"
   mcctl push ... --name castle      # choose the world's name on the server
   ```

   The name defaults to the folder name (`My World` → `my-world`). It must not
   already exist on the server. Tell an admin when the upload is done.

If `mcctl push` says the token was refused or a newer token ships, update mcctl
and run `mcctl login` again:

- Nix: `nix profile upgrade mcctl`
- uv: `uv tool install --reinstall "git+https://..."`

## What the server accepts (format `mcctl-push/1`)

- **Manifest:** `incoming/<id>.json` is uploaded after the archive, so its
  presence marks a complete upload. It holds the name, the Minecraft version and
  DataVersion, and the archive's size, sha256 and file count. It is no older
  than 7 days.
- **Archive:** `incoming/<id>.tar.gz` has a single top-level `world/` directory
  and contains only regular files and directories: no links, no absolute or `..`
  paths. It is at most 8 GiB unpacked and 200k files.
- **World:** `world/level.dat` parses as NBT, its version matches the manifest,
  the overworld's region folder exists (`world/region/`, or
  `world/dimensions/minecraft/overworld/region/` since 26.x), and `WasModded`
  is false (vanilla only). The seed comes from `level.dat`, or since 26.x from
  `world/data/minecraft/world_gen_settings.dat`.

A rejected upload is logged and deleted. A failure on the server's side (S3,
cluster) leaves the upload for the next pass. The imported world is created as
`VANILLA` at the save's own version, with that version pinned, so it is never
upgraded by accident. Check the log with `journalctl -u mcctl-import` on the
host (kilenflex: `just push-log`).

## For admins: one-time setup

1. **Bucket:** create one, e.g. `kilenflex-push` on Wasabi (any S3-compatible
   store with an `https://` endpoint works).
   If you can, add a lifecycle rule that expires `incoming/` after 14 days, which
   cleans up uploads that never got a manifest.

2. **Two keys** (Wasabi sub-users, IAM users, …), with your bucket name in
   the policies:

   - Player key (put-only). A leaked token can only drop files that the server
     verifies:

     ```json
     {"Version": "2012-10-17", "Statement": [{
       "Effect": "Allow",
       "Action": ["s3:PutObject", "s3:AbortMultipartUpload"],
       "Resource": "arn:aws:s3:::kilenflex-push/incoming/*"}]}
     ```

   - Importer key:

     ```json
     {"Version": "2012-10-17", "Statement": [
       {"Effect": "Allow", "Action": "s3:ListBucket",
        "Resource": "arn:aws:s3:::kilenflex-push",
        "Condition": {"StringLike": {"s3:prefix": "incoming/*"}}},
       {"Effect": "Allow", "Action": ["s3:GetObject", "s3:DeleteObject"],
        "Resource": "arn:aws:s3:::kilenflex-push/incoming/*"}]}
     ```

3. **Secrets:** keep both keys in your secret store. kilenflex uses four flat
   sops keys (`just secrets`):

   - `push-s3-access-key-id` and `push-s3-secret-access-key`: the importer key,
     deployed to the host.
   - `push-player-access-key-id` and `push-player-secret-access-key`: the player
     key. These are only read when sealing the token and are never deployed.

4. **Enable the importer:** set `services.mcctl.server.import.enable = true`,
   and set `import.tokenFile` to a file rendered from the importer key. See
   [server.md](server.md#5-import-only-an-s3-inbox-and-two-keys) for the
   token format and a sops-nix example. In kilenflex this is
   `my.minecraft.push.enable = true`; check `endpoint` and `region` against
   the bucket's region, then deploy.

5. **Seal the player token** into this repo and commit it. Pipe the player
   token JSON (same format as the importer's, but with the player key) into
   `mcctl token seal`:

   ```sh
   jq -n --arg id "$PLAYER_KEY_ID" --arg secret "$PLAYER_SECRET" '{
       format: "mcctl-push-token/1",
       endpoint: "https://s3.eu-central-1.wasabisys.com",
       region: "eu-central-1", bucket: "kilenflex-push",
       access_key_id: $id, secret_access_key: $secret}' \
     | mcctl token seal -o src/mcctl/data/push-token.enc   # asks for the passphrase twice
   git add src/mcctl/data/push-token.enc && git commit -m "push token" && git push
   ```

   In kilenflex, `just push-token-seal` builds that JSON from sops and the
   host config.

   Use a long random passphrase, five or more diceware words. The sealed file
   ships with every copy of mcctl, so anyone who has it can try guesses offline.
   scrypt makes each guess expensive, but it can't save a weak passphrase. Give
   the passphrase to players out of band.

   `mcctl token seal` reads the plain token JSON on stdin and stamps a new
   `token_id`. It derives a key with scrypt (random salt) and encrypts with
   AES-256-GCM; the header, including `token_id`, is authenticated too. Then it
   writes the file. It touches neither S3 nor the cluster. `mcctl token info`
   shows the packaged and installed token ids.

## Rotating

- **The token leaked:** revoke the player key, create a new one, put it in
  your secret store, seal it again (step 5), commit and push. Players upgrade and
  `mcctl login` again with the same passphrase.
- **The passphrase leaked as well:** do the same with a new passphrase.

## After an import

```sh
mcctl list                 # the new world is there, not active
mcctl show castle          # TYPE/VERSION pinned to the save's version
mcctl switch castle
```

If `worlds/<name>` already held files (e.g. after `mcctl rm` without `--purge`),
they are moved aside to `worlds/.<name>.pre-import-<time>`, not overwritten.
