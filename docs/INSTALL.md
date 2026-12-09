# Install and set up raspbpi

The full step-by-step guide for a Raspberry Pi 3: prepare the Pi, install,
turn on ad blocking, set up the Discord bot, control it from your phone, and
use the grocery planner and Tidy Nook. Back to the [README](../README.md).

## 1. Prepare the Pi

* **Raspberry Pi OS Lite (64-bit)**, Bookworm or newer. Flash it with Raspberry
  Pi Imager, and enable SSH in the imager settings. The Pi 3 runs the 64-bit OS
  fine, and YouTube playback needs it (see [YouTube notes](#youtube-notes)).
* Use **Ethernet** if you can. Wi-Fi works, but wired is more reliable for DNS and audio.
* Use a proper 5 V / 2.5 A power supply. The dashboard shows "under-voltage" if
  yours is too weak.
* Give the Pi a **fixed IP address**. The easiest way is a DHCP reservation in
  your router. Alternatively, set it on the Pi (adjust the names and addresses to your network):

  ```bash
  nmcli con show                                     # find your connection name
  sudo nmcli con mod "Wired connection 1" ipv4.method manual \
       ipv4.addresses 192.168.1.2/24 ipv4.gateway 192.168.1.1 ipv4.dns "1.1.1.1 9.9.9.9"
  sudo nmcli con up "Wired connection 1"
  ```

  Setting `ipv4.dns` to a public resolver means the Pi itself keeps working
  even while the ad blocker is stopped.

## 2. Install

```bash
sudo apt install -y git
git clone https://github.com/alex-antohi/raspbpi.git
cd raspbpi
sudo ./install.sh
```

The installer:

* installs Python, FFmpeg and Opus, plus Deno (the JavaScript runtime yt-dlp needs for YouTube)
* creates a `raspbpi` system user and a virtualenv in `/opt/raspbpi`
* writes `/etc/raspbpi/config.yaml` with a random dashboard token, and prints that token
* installs and starts `raspbpi.service`, which starts at boot
* on a **32-bit** OS (`uname -m` says `armv7l`), also installs build tools: a few
  Python packages have no ready-made 32-bit builds and get compiled, so the first
  install takes 20–40 minutes on a Pi 3

Open the dashboard at **`http://<pi-ip>:8080/`** and enter the 6-character
**dashboard code** the installer printed (e.g. `k7m4p2`). Each device asks
only once. To see it again, run `sudo raspbpi token`; to change it, run
`sudo raspbpi token random` or `sudo raspbpi token <your-code>` (4–64 letters or
digits). A device that enters 10 wrong codes has to wait 5 minutes, so short
codes are safe on your home network.

To update later: `~/raspbpi/update.sh` (pulls from GitHub, then installs). Your config and data are kept.

## 3. Turn on network-wide ad blocking

In your router's admin page, find **LAN / DHCP settings → DNS server** and
enter the Pi's IP address as the only DNS server. Devices pick this up the next
time they renew their lease (reconnect Wi-Fi or reboot them).

To test from any computer:

```bash
nslookup doubleclick.net <pi-ip>     # -> 0.0.0.0 (blocked)
nslookup github.com <pi-ip>          # -> a real address
```

Notes:

* **Stopping the `adblock` module stops DNS for every device that uses the Pi.**
  To turn blocking off temporarily, use **Pause** (dashboard, or
  `raspbpi api m/adblock/pause -d '{"minutes": 10}'`). DNS keeps working while paused.
* If a site breaks, find the blocked domain under *Recent queries* and click
  **Allow** (or add it to `allowlist` in the config).
* Some routers also hand out their own IPv6 DNS server, which bypasses the Pi.
  If ads still show up, turn off "IPv6 DNS"/RDNSS in the router, or add `"::"` to
  `adblock.listen` and give the Pi's IPv6 address as DNS.
* Device names like `printer.lan`: add `conditional_forwarding: {lan: 192.168.1.1}`
  so those queries go to your router.
* Blocklists are re-downloaded every 24 h. Add more under `blocklists:`. Hosts
  files, plain domain lists and AdGuard/uBlock `||domain^` lists all work. A Pi 3
  has 1 GB RAM: 300k domains take about 25 MB (briefly double that while lists
  refresh), so don't stack too many huge lists.

## 4. Set up the Discord music bot

1. Go to <https://discord.com/developers/applications>, click **New Application**, and give it a name.
2. Open the **Bot** tab and click **Reset Token**. Copy the token.
3. On the same page, under **Privileged Gateway Intents**, enable **Message Content Intent**.
   This is only needed for `!play`-style prefix commands. Slash commands work without it;
   set `prefix_commands: false` if you only want slash commands.
4. Put the token in `/etc/raspbpi/config.yaml`:
   ```yaml
   modules:
     music:
       token: "paste-it-here"
   ```
   Or keep it out of the config: add `DISCORD_TOKEN=paste-it-here` to `/etc/raspbpi/env`.
5. Run `raspbpi restart music` (or click Restart in the dashboard).
6. Invite the bot: the music card in the dashboard shows an **invite link**, which is
   also in the logs (`journalctl -u raspbpi | grep Invite`). It asks for the
   `bot` + `applications.commands` scopes and the Connect, Speak, Send Messages
   and Embed Links permissions.

Slash commands can take a moment to appear the first time. To make them appear
instantly in your own server, put its ID in `guild_ids` (in Discord: Settings →
Advanced → Developer Mode, then right-click the server → Copy Server ID).

### Commands

All commands work as `/command` and as `!command` (and by @mentioning the bot).

| Command | Aliases | |
|---|---|---|
| `/play <song or URL>` | `p` | Search YouTube, or play a video/playlist/SoundCloud/Bandcamp/... URL |
| `/playnext <song or URL>` | `pn`, `playtop` | Put it at the top of the queue |
| `/skip` | `s`, `next` | Skip the current song |
| `/skipto <n>` | `jump` | Jump to queue position *n* |
| `/pause`, `/resume` | | |
| `/stop` | | Stop and clear the queue |
| `/queue [page]` | `q` | Show the queue |
| `/nowplaying` | `np` | Current song with a progress bar |
| `/seek <time>` | | e.g. `1:30`, `90`, `1m30s` |
| `/volume [0-200]` | `vol` | |
| `/loop [off/track/queue]` | `repeat` | No argument cycles through the modes |
| `/shuffle`, `/clear` | | |
| `/remove <n>`, `/move <from> <to>` | `rm`, `mv` | |
| `/join`, `/leave` | `summon`, `dc` | |
| `/help` | | |

The bot leaves after 5 minutes with nothing to play, or 1 minute after everyone
else has left the channel. You can change both in the config. To control the
queue you need to be in the bot's voice channel.

### YouTube notes

YouTube changes often, and yt-dlp keeps up. **If songs stop playing, update yt-dlp first:**

```bash
sudo /opt/raspbpi/venv/bin/pip install -U "yt-dlp[default]" && raspbpi restart music
```

* yt-dlp needs a JavaScript runtime for YouTube. The installer sets one up:
  Deno on 64-bit Raspberry Pi OS, or Node.js 22 on a 32-bit OS (Deno has no
  32-bit build, and Node 22 is the last version with official 32-bit ARM builds;
  it gets security fixes until April 2027, so switching to the 64-bit OS is the
  long-term option).
* If YouTube says "Sign in to confirm you're not a bot", export a `cookies.txt` from a
  logged-in browser, copy it to `/etc/raspbpi/cookies.txt`
  (`sudo chown root:raspbpi` and `chmod 640` it), and set `cookies_file: /etc/raspbpi/cookies.txt`.
* A Pi 3 handles one or two servers playing at the same time comfortably.
  Spotify links aren't supported (they're DRM-protected). Search by song name instead.

## 5. Everyday use

```bash
raspbpi list                     # all modules and their state
raspbpi stop music               # stop a module (remembered across reboots)
raspbpi start music
raspbpi restart adblock          # re-reads config.yaml for that module
raspbpi status adblock           # detailed JSON status
raspbpi api m/adblock/stats      # any API endpoint (see [API.md](API.md))
raspbpi notify "Backup done"     # push an alert to your phone
sudo raspbpi token random        # new short dashboard code (or: sudo raspbpi token mycode)
journalctl -u raspbpi -f         # live logs
sudo systemctl restart raspbpi   # restart everything
```

(The installer adds you to the `raspbpi` group so the CLI can read the config.
Log out and back in once before using it without `sudo`.)

**Starting/stopping vs. `enabled:` in the config.** `enabled:` decides what
runs at boot. When you start or stop a module from the dashboard or CLI, that
choice is remembered (in `/var/lib/raspbpi/state.json`) until you edit that
module's `enabled:` line in the config again.

**Config changes:** edit `/etc/raspbpi/config.yaml`, then restart only the
module you changed. Restarting a module re-reads the file. New plugin files
need a full `sudo systemctl restart raspbpi`.

## 6. Control it from your Android phone

The dashboard is built as a phone app. It has tabs for **Home**, **Ad block**,
**Music**, **System** and **Logs**, and buttons big enough for your thumb.
From your phone you can:

* switch modules on/off, and see errors when something fails
* pause ad blocking, or allow a blocked site with one tap from *Recent queries*
* control the music bot: pause, skip, shuffle, loop, volume, add songs, reorder or remove queue entries
* check temperature, CPU, memory, disk and power-supply warnings
* read the live logs (filter by module or level)
* restart raspbpi, reboot the Pi, or shut it down
* get **push notifications** when something goes wrong (see [Notifications](#notifications-on-your-phone))

**Language:** the dashboard starts in Romanian. Switch between *Română* and
*English* on the **System** tab (or on the login screen). Each phone remembers
its own choice. Phone notifications are written by the Pi, so their language is
set in the config instead: `server.language: ro` or `en`.

### At home: add it to your home screen

1. On the phone, open Chrome at `http://<pi-ip>:8080` and enter the dashboard code.
2. Tap Chrome's menu **⋮ → Add to Home screen**.

You get a raspbpi icon that opens straight into the dashboard. It works on
your home Wi-Fi.

### From anywhere, as a full app: Tailscale

[Tailscale](https://tailscale.com) (free for personal use) gives your phone a
private, encrypted connection to the Pi wherever you are, without opening any
ports on your router. It also provides HTTPS, which Android needs before it
installs the dashboard as a real full-screen app.

1. On the Pi: `curl -fsSL https://tailscale.com/install.sh | sh`, then `sudo tailscale up`.
   Open the link it prints and log in.
2. On the phone: install **Tailscale** from the Play Store and log in with the same account.
3. In the Tailscale admin console under **DNS**, enable **MagicDNS** and **HTTPS Certificates**.
4. On the Pi: `sudo tailscale serve --bg 8080`. It prints an address like
   `https://raspberrypi.tail1234.ts.net`.
5. Open that address in Chrome on the phone, then tap **⋮ → Install app** (or the
   **Install app** button on the System tab).

The address only works for devices logged into your Tailscale account. It is
not public. (Don't use `tailscale funnel`, which *would* make it public.)

**Bonus: ad blocking on mobile data.** In the Tailscale admin console under
**DNS**, add a custom nameserver with the Pi's Tailscale IP (run
`tailscale ip -4` on the Pi) and turn on *Override local DNS*. Whenever
Tailscale is on, your phone then uses the Pi's ad blocker, even away from
home. The catch: while the Pi is off, the phone can't look up names until you
turn Tailscale off.

### Notifications on your phone

The `notify` module sends alerts to the free **ntfy** app. You don't need an
account. You get a notification when:

| | |
|---|---|
| a module crashes or fails to start, and again when it's running again | 🔴 / ✅ |
| the Pi restarted unexpectedly (power cut, crash), or just "Pi is up" after a normal reboot (silent) | ⚡ |
| the CPU gets too hot, the power supply is too weak (under-voltage), or the SD card / memory runs low | 🔥 🔌 |
| your internet / upstream DNS stops answering, and when it's back | 🚨 |

Setup:

1. Install **ntfy** from the Play Store (or F-Droid).
2. In the app, tap **+** and enter your topic. The installer printed it, and it's
   also on the dashboard's **System** tab and under `modules.notify.topic` in the config.
3. On the System tab, tap **Send test**.

Tapping a notification opens the matching dashboard tab. If you use Tailscale,
set `click_url` to your `https://….ts.net` address so that also works away from home.

Good to know:

* On the public ntfy.sh server, **the topic name works like a password**:
  anyone who knows it can read your alerts. The installer generates a random
  one. Don't share it.
* The same alert is sent at most once every 30 minutes. A problem that keeps
  happening only alerts once, until it's fixed.
* If the internet is down, alerts wait and are delivered (with the original
  time) once it's back, for up to an hour.
* To mute everything, switch off the **notify** module on the Home tab. To
  turn off one kind of alert, use `events:` in the config. All alerts are also
  listed on the System tab, even with notify off.
* Send your own alerts from scripts or cron jobs:
  `raspbpi notify "Backup done" "42 GB copied"`, or POST to `/api/notifications`.
  In your own modules, call `self.notify("title", "message")`.
* Already installed before this existed? Copy the `notify:` section from
  `config.example.yaml` into `/etc/raspbpi/config.yaml`, pick a random topic
  (e.g. `raspbpi-` followed by 16 random letters/digits), then run `sudo systemctl restart raspbpi`.

### Full screen without Tailscale (no address bar)

Android only opens a web app full-screen if it comes over HTTPS. On your home
Wi-Fi you can tell Chrome to trust the Pi's plain address instead:

1. In Chrome on the phone, open `chrome://flags`, search for **Insecure origins
   treated as secure**, set it to **Enabled**, and enter
   `http://192.168.1.50:8080,http://192.168.1.50:4321` (your Pi's address:
   dashboard, then Tidy Nook).
2. Tap **Relaunch**.
3. Delete the old home-screen icon, open the dashboard, and tap **⋮ → Install
   app** (or **Add to Home screen → Install**).

It now opens like a normal app, without the address bar. Repeat on each phone.

### A terminal on the phone

For anything the dashboard doesn't do (installing packages, editing the
config), use SSH. Install **Termux** (from F-Droid), then
`pkg install openssh` and `ssh <your-user>@<pi-ip>`. With Tailscale, use the
Pi's Tailscale name instead of its IP to connect from anywhere. Apps such as
ConnectBot work too.

### "Seeing the Pi's screen"

Raspberry Pi OS **Lite** has no desktop, so there is no screen to share. The
dashboard and SSH are how you see what's happening. If you run the desktop
version of Raspberry Pi OS, the official
[Raspberry Pi Connect](https://www.raspberrypi.com/software/connect/) service
shows the Pi's desktop in your phone's browser (`sudo apt install rpi-connect`,
then `rpi-connect signin`). On Lite, `rpi-connect-lite` gives you a remote
terminal in the browser instead. Check that page for which Pi models and OS
versions support screen sharing.

## 7. Grocery planner

Open the **Groceries** tab in the dashboard and upload your price list. It's a
CSV file like this, which you can export from Excel or Google Sheets:

```csv
Item,Category,Amount,Price per unit (RON),Total (RON)
Milk eco 3.5% (lapte),Dairy,7 L,7.59 /L,53.13
Eggs eco (oua),Dairy & eggs,2 cartons (10 pcs),18.99 /carton,37.98
Pumpkin (dovleac),Vegetables,1.928 kg,1.99 /kg,3.84
Canned tomatoes,Canned,1.6 kg (4 x 400 g),19.97 /kg,31.96
```

`Total` is what you paid for `Amount`. The `Price per unit` column is only
shown, never used in calculations. A `TOTAL` row at the end is ignored.
Semicolon-separated files with decimal commas (Romanian Excel) work too.

**What one + adds:**

| Amount in the CSV | + adds | Price per + |
|---|---|---|
| `7 L`, `24 bottles`, `2 cartons`, `1 can`, `1 jar`, `1 bar` | one litre / bottle / carton… | Total ÷ count |
| `2 kg` (whole kilos) | 1 kg | Total ÷ kilos |
| `1.6 kg (4 x 400 g)` (multipacks) | one 400 g item | Total ÷ 4 |
| anything else: `95 g`, `1.928 kg`, `8 pcs` | the same amount as last time | Total |

Items you bought more than one of show a **usual N** button that sets the
quantity straight to last time's amount (e.g. 24 waters). **Repeat last shop**
fills the whole list with last time's amounts. The total then matches your CSV,
and you can tap **−** on what you don't need.

Items, categories and amounts are always shown exactly as written in your CSV
(only the app's own buttons and labels are translated).

**Search** (🔍 under the total, pinned while you scroll) ignores diacritics
(`oua` finds `ouă` and the other way round), matches every word you type in
any order (`lapte eco`), and looks at item names, categories and amounts. In
the **List** view it shows matching items already on your list (to tick off)
*and* matching items from the price list you can still add with **+**.

**Budget:** open *Buget*, type how much money you have, and set the day your
salary arrives (default the 6th; when that falls on a Saturday or Sunday the
salary counts as arriving the Friday before). The app shows:

* what's **left** after the current list (red when you go over),
* the **next salary** date and how many days that is,
* **per day** and **per week**: what's left, spread over the days until payday.

Everything updates as you tap + and −, and the key numbers are repeated in the
pinned bar. The budget is stored on the Pi, so it's shared between phones. To
change the weekend rule, set `modules.groceries.payday_weekend` to `before`
(Friday, default), `after` (Monday) or `none`.

**In the shop:** switch to **List** and tap items to tick them off. The bar at
the top shows what's still left to buy. **Share / copy list** sends the list to
WhatsApp, notes and so on.

**Updating prices:** upload a new CSV any time (Groceries tab, then
*Price list (CSV)*, then *Upload new CSV*). Your current list is kept, matched
by item name. Items that are no longer in the CSV drop off. The list lives on
the Pi, so every phone in the house sees and edits the same list.

**The CSV on the Pi is saved as you go.** Editing an item (✎: name, category,
amount, price paid), deleting one (🗑), adding one (*+ Adaugă produs*) or
scanning a receipt all write straight into
`/var/lib/raspbpi/groceries/catalog.csv`. *Download current* always gives you
the up-to-date file (it opens fine in Excel, diacritics included). The last 30
versions are kept in `groceries/history/`, and *Undo last change* steps back one.

**Scanning receipts (offline).** Tap **📷 Scanează bon** and photograph the
receipt: flat, in good light, filling the screen. The phone shrinks the photo
and the Pi reads it with Tesseract. Nothing goes to the internet. A Pi 3 takes
from a few seconds up to a minute. You then see what was found: name, amount,
price, and whether it matches the receipt's TOTAL. Fix anything that's wrong,
untick what you don't want, and for each line choose **+ Produs nou** or an
item you already have (that updates its amount and price; your name and
category stay). *Salvează în CSV* saves it. The Pi remembers which receipt name
went with which item, so next time it's picked for you. `install.sh` installs
Tesseract (`tesseract-ocr`, `tesseract-ocr-ron`).

## 8. Tidy Nook

Open **http://<pi-ip>:4321** on any computer or phone. The first time, it asks
**who's using it (Alice / Bob)** and remembers the answer on that device. The
**👤** button in the corner switches person. Each person's links, ideas,
videos and songs are stored separately on the Pi
(`/var/lib/raspbpi/tidynook/users/alice.json`, `bob.json`, each with a `.bak`
of the previous version). That means the same nook follows you to every
device. The dashboard's Home tab has a **Tidy Nook** tile too.

* **Use it as the browser home page** on your PCs: set `http://<pi-ip>:4321` as
  the startup and home page, just like `localhost:4321` before.
* **Bring your existing data over:** in the Windows copy (`localhost:4321`),
  click **export backup** in the footer. Then on the Pi's Tidy Nook, as the
  right person, click **import**.
* **Music files for the radio:** copy them into `/var/lib/raspbpi/tidynook/music`
  (sub-folders are fine), then click ↻. From Windows:
  `scp *.mp3 pi@raspberrypi.local:/tmp/`, then on the Pi
  `sudo mv /tmp/*.mp3 /var/lib/raspbpi/tidynook/music/`.
  YouTube links work without any files.
* **Updates:** Tidy Nook stays its own project. The installer keeps a copy in
  `~/tidy-nook` on the Pi and serves its `public/` folder, so after you push
  changes from Windows, run `sudo ./install.sh` on the Pi to pick them up.
  To use another repo, run `TIDY_NOOK_REPO=<url> sudo -E ./install.sh`; to
  skip it, run `--no-tidy-nook`. Names and port are in the config:
  `modules.tidynook.users` and `port`.

## Troubleshooting

| Problem | Fix |
|---|---|
| `adblock` failed: "port 53 already in use" | Another DNS server is running. Find it with `sudo ss -lunp 'sport = :53'`. For systemd-resolved, set `DNSStubListener=no` (the installer prints the exact command). Otherwise disable dnsmasq/pihole. |
| Devices still see ads | Check that the device's DNS is the Pi (`nslookup doubleclick.net` with no server argument). Check for IPv6 DNS from the router, and for browsers using their own "secure DNS"/DoH (Chrome/Firefox settings). |
| `music` failed: "no Discord bot token" | See [step 4](#4-set-up-the-discord-music-bot). |
| `music` failed: Message Content intent | Enable it in the Developer Portal, or set `prefix_commands: false`. |
| "Couldn't play ...: Sign in to confirm" / format errors | Update yt-dlp; check `raspbpi status music` shows a JS runtime; add cookies. See [YouTube notes](#youtube-notes). |
| Audio stutters | Use Ethernet, check `sysinfo` for throttling/under-voltage, and lower `max_playlist`/`workers`. |
| Dashboard asks for a code | `sudo raspbpi token` shows it; `sudo raspbpi token random` makes a new short one. |
| "Too many wrong codes" | That device tried 10 wrong codes; wait 5 minutes (other devices aren't affected). |
| "Reboot Pi" says access denied | Re-run `sudo ./install.sh` (it installs the polkit rule in `/etc/polkit-1/rules.d/50-raspbpi.rules`). |
| No notifications arrive | On the System tab, check that `notify` is running and tap **Send test**. In the ntfy app, check the topic matches exactly. Android battery saver can delay ntfy: set the app to "Unrestricted" battery use. |
| No "Install app" option on the phone | Android only installs full apps over HTTPS. Use "Add to Home screen", or set up [Tailscale](#from-anywhere-as-a-full-app-tailscale). |
