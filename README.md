# Game Center

One window for every game on a Windows PC: modern PC games and emulated games, with artwork, ratings
and descriptions filled in for you. It runs entirely on your own computer.

**Modern tab**
- Finds games installed through Steam and Epic, plus any folders you add
- Gets cover art, descriptions, ratings and similar-game suggestions from public store pages
- Links to guides and wikis for each game
- No account or key needed. A Steam Web API key is optional, and adds the games you own but haven't installed

**Emulation tab** (`emu.py`, once a separate app called Emu Center)
- Scans your folders for Switch, Switch 2, Wii U, GameCube, Wii, N64, SNES, GBA, DS and 3DS games
- Finds the emulator you have for each system and starts the game in it
- Gets box art from the [libretro thumbnail library](https://github.com/libretro-thumbnails), with details from Steam and Nintendo's store

No games, emulators, system files or artwork are included. Use your own, from games you own.

## Run it
You need Windows and Python 3.13.

```powershell
py -3.13 -m pip install pywebview
py -3.13 app.py
```

Without `pywebview` it opens in your browser instead. Add `--emu` to start on the Emulation tab.

To make a standalone `Game Center.exe`, install PyInstaller too and run `build.bat`. `Start Game Center.bat` then opens it.

## Files
| File | What it does |
|---|---|
| `app.py` | Local server, Modern library, window |
| `emu.py` | Emulation library: scanning, emulators, box art |
| `index.html` | The whole interface |
| `build.bat` | Builds the `.exe` |

Your library, settings and covers are saved next to the app and are ignored by Git. The server only listens on
`127.0.0.1:8130`, so other computers can't reach it.

Not affiliated with Valve, Epic Games, Nintendo or Metacritic. Names and artwork belong to their owners.
