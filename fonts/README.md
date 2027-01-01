# Fonts

## Bundled (SIL Open Font Licence)

These come with the station, so the on-screen guide and Producer templates
render the same on every install. Licences are in `licences/`. All from the
Google Fonts repository (github.com/google/fonts, `ofl/`).

| Family | Files | Good for |
|---|---|---|
| Barlow | Regular, Medium, SemiBold, Bold | the guide's default; clean broadcast sans |
| Barlow Semi Condensed | Medium, Bold | tight captions, listings |
| Fira Sans | Regular, Medium, Bold | readable body text |
| Fira Sans Condensed | Regular, Bold | narrow listings |
| Titillium Web | Regular, SemiBold, Bold | 80s/90s technical look |
| Bebas Neue | Regular | big display titles |
| VT323 | Regular | terminal / teletext feel |
| Press Start 2P | Regular | 8-bit / games |
| Righteous | Regular | retro display |
| Russo One | Regular | sport / bold display |
| Share Tech Mono | Regular | monospace clocks and codes |

The guide's font is chosen in Station › Subtitles & guide. Only OFL (or
similarly redistributable) families belong in this list; `.gitignore` names
each one, so anything else dropped in here stays local.

## Your own fonts


On-screen text (channel idents, title cards, teletext, testcards) is drawn with
a **monospace TrueType font**. The first time the station starts it copies the
free Share Tech Mono to `fonts/Courier-Bold.ttf`, so you only need to do
anything here if you would like a different one.

## What to do

Drop a monospace `.ttf` into this folder and point `font_file` in
`config/graphics_config.json` (Branding / graphics settings) at it. The default
config expects:

```
fonts/Courier-Bold.ttf
```

Good, freely-licensed choices that match the retro-broadcast look:

- **Courier Prime** (SIL OFL) — https://fonts.google.com/specimen/Courier+Prime
- **DejaVu Sans Mono** (free; usually already at `/usr/share/fonts/truetype/dejavu/`)
- Any Courier / monospace TTF you have the right to use.

Example, using the system DejaVu font instead of bundling one:

```bash
cp /usr/share/fonts/truetype/dejavu/DejaVuSansMono-Bold.ttf fonts/Courier-Bold.ttf
```

Restart the station after changing it.
