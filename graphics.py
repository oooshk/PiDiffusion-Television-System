import logging
import json
import threading
from pathlib import Path
from typing import Dict, Any, Tuple, Optional
from PIL import Image, ImageDraw, ImageFont
from datetime import datetime

logger = logging.getLogger(__name__)


class GraphicsGenerator:
    """Generates retro TV graphics, idents, and overlays."""

    def __init__(self, graphics_config_path: str, output_dir: str = "graphics/output"):
        """Initialize graphics generator."""
        self.config_path = Path(graphics_config_path)
        # Per-file cache: {resolved path: (mtime_ns, config dict)}. See _current.
        self._cfg_cache: Dict[Path, Tuple[Optional[int], Dict[str, Any]]] = {}
        self._cfg_lock = threading.Lock()
        self.graphics_config = self._load_config(graphics_config_path)
        self.output_dir = Path(output_dir)
        self.output_dir.mkdir(parents=True, exist_ok=True)

    # ------------------------------------------------------------ per channel
    # graphics_config.json is a SPLITTABLE file: every channel may have its own
    # (channels.SPLITTABLE), and channel 4's says "Channel B / CB". But this
    # object was built once at import against the shared path and cached the
    # contents on the instance, so every channel — and the Producer, and every
    # card that asks for the station name — got the FIRST station's identity for
    # the life of the process. Reported 2026-08-12: "the producer section,
    # station identity doesn't match the station that's been selected".
    #
    # Resolved per CALL, which is the rule the rest of this station follows and
    # which teletext.pages_dir()'s docstring spells out: a path captured at
    # start-up pins every channel to whichever one booted first. Cached against
    # the resolved path AND its mtime, so the playout path — which asks for this
    # on every card, aston and clock — pays a stat() rather than a read, and an
    # edit made in the UI is picked up without a restart.
    def _resolved_path(self) -> Path:
        try:
            import channels
            return Path(channels.config_path("graphics_config.json"))
        except Exception:  # noqa: BLE001 — a station with no channels module
            return self.config_path

    # One cached dict PER FILE, never one shared slot. This used to keep a
    # single self.graphics_config that each call swapped to its own channel's
    # file and then returned — so a browser asking for Channel B's identity
    # while playout (always asking for the on-air channel, on every card and
    # clock) swapped it back got Channel A's dict. Seen 2026-12-09: the header stayed
    # "Channel A" after switching the UI to Channel B.
    def _current(self) -> Dict[str, Any]:
        """This channel's graphics config, reloaded if the file changed."""
        path = self._resolved_path()
        try:
            stamp = path.stat().st_mtime_ns
        except OSError:
            stamp = None
        with self._cfg_lock:
            hit = self._cfg_cache.get(path)
            if hit is not None and hit[0] == stamp:
                return hit[1]
        cfg = self._load_config(str(path))
        with self._cfg_lock:
            self._cfg_cache[path] = (stamp, cfg)
        return cfg

    @property
    def graphics_config(self) -> Dict[str, Any]:
        """The calling channel's config (per request / per playout scope)."""
        return self._current()

    @graphics_config.setter
    def graphics_config(self, value: Dict[str, Any]) -> None:
        path = self._resolved_path()
        try:
            stamp = path.stat().st_mtime_ns
        except OSError:
            stamp = None
        with self._cfg_lock:
            self._cfg_cache[path] = (stamp, value)

    def _write_path(self) -> Path:
        """Where a change belongs. Reads fall back to the shared file; a WRITE
        must fork rather than follow that fallback, or editing channel 4's
        branding would overwrite the main station's — see
        channels.config_write_path."""
        try:
            import channels
            return Path(channels.config_write_path("graphics_config.json"))
        except Exception:  # noqa: BLE001
            return self.config_path

    def save_config(self) -> bool:
        """Persist the current config to disk (so the encoder picks up DOG etc.)."""
        try:
            path = self._write_path()
            path.parent.mkdir(parents=True, exist_ok=True)
            cfg = self._current()
            with open(path, 'w') as f:
                json.dump(cfg, f, indent=2)
            # The write may have FORKED a copy for this channel, so the file
            # this channel resolves to may now be a different one: forget the
            # cached copies and let the next read load whatever is on disk.
            with self._cfg_lock:
                self._cfg_cache.clear()
            return True
        except Exception as e:  # noqa: BLE001
            logger.error(f"Failed to save graphics config: {e}")
            return False

    def _load_config(self, config_path: str) -> Dict[str, Any]:
        """Load graphics configuration."""
        try:
            with open(config_path, 'r') as f:
                return json.load(f)
        except Exception as e:
            logger.error(f"Failed to load graphics config: {e}")
            return self._default_config()

    def _default_config(self) -> Dict[str, Any]:
        """Return default graphics configuration."""
        return {
            'channel_name': 'Example Television',
            'channel_short': 'ETV',
            'crt_effects_enabled': False,
            'crt_scanline_strength': 0.15,
            'font_file': None,
            'text_color': 'FFFFFF',
            'ident_opacity': 0.8,
            'show_time_overlay': True,
            'show_channel_logo': True,
            'show_program_title': True,
            # Lower-third "coming up next" aston over the tail of each programme
            # (direct playout only) — see direct_playout._arm_aston.
            'coming_up_aston': True,
            'coming_up_aston_lead_seconds': 30,
            'coming_up_aston_tags': [],
            'coming_up_aston_start': '00:00',
            'coming_up_aston_end': '00:00',
        }

    def _get_font(self, size: int = 24) -> ImageFont.FreeTypeFont:
        """Get font for text rendering."""
        font_file = self.graphics_config.get('font_file')

        if font_file and Path(font_file).exists():
            try:
                return ImageFont.truetype(font_file, size)
            except Exception as e:
                logger.warning(f"Failed to load font {font_file}: {e}")

        # Fallback to default font
        try:
            return ImageFont.load_default()
        except:
            return None

    def _hex_to_rgb(self, hex_color: str) -> Tuple[int, int, int]:
        """Convert hex color to RGB tuple."""
        hex_color = hex_color.lstrip('#')
        return tuple(int(hex_color[i:i+2], 16) for i in (0, 2, 4))

    def generate_ident_overlay(self, resolution: Tuple[int, int] = (1920, 1080),
                              text: str = None) -> Path:
        """Generate channel ident overlay."""
        width, height = resolution
        img = Image.new('RGBA', (width, height), (0, 0, 0, 0))
        draw = ImageDraw.Draw(img)

        # Draw semi-transparent background at bottom
        bg_height = 120
        draw.rectangle(
            [(0, height - bg_height), (width, height)],
            fill=(0, 0, 0, 150)
        )

        # Draw channel logo/text
        font_size = int(width * 0.08)
        font = self._get_font(font_size)
        text_color = self._hex_to_rgb(self.graphics_config['text_color'])

        channel_name = self.graphics_config['channel_name']
        text_bbox = draw.textbbox((0, 0), channel_name, font=font)
        text_width = text_bbox[2] - text_bbox[0]
        x = (width - text_width) // 2
        y = height - bg_height + 20

        draw.text((x, y), channel_name, fill=(*text_color, 255), font=font)

        # Optional: Add custom text (program title, time, etc.)
        if text:
            small_font = self._get_font(int(font_size * 0.6))
            text_bbox = draw.textbbox((0, 0), text, font=small_font)
            text_width = text_bbox[2] - text_bbox[0]
            x = (width - text_width) // 2
            y = height - bg_height + 70
            draw.text((x, y), text, fill=(*text_color, 200), font=small_font)

        # Save overlay
        output_path = self.output_dir / f"ident_{int(datetime.now().timestamp())}.png"
        img.save(output_path, 'PNG')
        logger.debug(f"Generated ident overlay: {output_path}")
        return output_path

    def generate_time_overlay(self, resolution: Tuple[int, int] = (1920, 1080),
                             time_str: str = None) -> Path:
        """Generate time display overlay."""
        if time_str is None:
            time_str = datetime.now().strftime("%H:%M")

        width, height = resolution
        img = Image.new('RGBA', (width, height), (0, 0, 0, 0))
        draw = ImageDraw.Draw(img)

        # Top-right corner time display
        font_size = int(width * 0.04)
        font = self._get_font(font_size)
        text_color = self._hex_to_rgb(self.graphics_config['text_color'])

        # Draw semi-transparent background
        text_bbox = draw.textbbox((0, 0), time_str, font=font)
        padding = 10
        bg_box = (
            width - (text_bbox[2] - text_bbox[0]) - padding * 2,
            padding,
            width - padding,
            padding + (text_bbox[3] - text_bbox[1]) + padding
        )
        draw.rectangle(bg_box, fill=(0, 0, 0, 120))

        # Draw time
        x = width - (text_bbox[2] - text_bbox[0]) - padding * 2
        y = padding + 5
        draw.text((x + 5, y), time_str, fill=(*text_color, 255), font=font)

        output_path = self.output_dir / f"time_{int(datetime.now().timestamp())}.png"
        img.save(output_path, 'PNG')
        return output_path

    def generate_program_title_overlay(self, resolution: Tuple[int, int] = (1920, 1080),
                                      title: str = "Program") -> Path:
        """Generate program title lower-third overlay."""
        width, height = resolution
        img = Image.new('RGBA', (width, height), (0, 0, 0, 0))
        draw = ImageDraw.Draw(img)

        # Bottom third, centered
        bar_height = 80
        y_pos = height - bar_height

        # Background bar
        draw.rectangle([(0, y_pos), (width, height)], fill=(0, 0, 0, 180))

        # Title text
        font_size = int(width * 0.05)
        font = self._get_font(font_size)
        text_color = self._hex_to_rgb(self.graphics_config['text_color'])

        text_bbox = draw.textbbox((0, 0), title, font=font)
        text_width = text_bbox[2] - text_bbox[0]
        x = (width - text_width) // 2
        y = y_pos + (bar_height - (text_bbox[3] - text_bbox[1])) // 2

        draw.text((x, y), title, fill=(*text_color, 255), font=font)

        output_path = self.output_dir / f"title_{int(datetime.now().timestamp())}.png"
        img.save(output_path, 'PNG')
        return output_path

    def get_config(self) -> Dict[str, Any]:
        """This CHANNEL's graphics configuration — see _current."""
        return self._current().copy()

    def update_config(self, updates: Dict[str, Any]) -> bool:
        """Update graphics configuration and persist it to disk."""
        self._current().update(updates)   # THIS channel's dict, merged in place
        logger.info(f"Graphics config updated: {updates}")
        return self.save_config()

    def cleanup_old_graphics(self, max_age_seconds: int = 3600) -> int:
        """Remove graphics files older than max_age."""
        import time
        current_time = time.time()
        count = 0

        try:
            for file_path in self.output_dir.glob('*.png'):
                if current_time - file_path.stat().st_mtime > max_age_seconds:
                    file_path.unlink()
                    count += 1
        except Exception as e:
            logger.error(f"Error cleaning up graphics: {e}")

        logger.debug(f"Cleaned up {count} old graphics files")
        return count
