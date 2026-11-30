"""
Rebuild the Bevy-coloured copies of Horilla's stylesheets.

Horilla writes its orange colour straight into a few CSS files. This command
copies each of them into bevy_ui/recolored/ with the colours swapped
(bevy_ui.palette.recolor). That folder is listed first in STATICFILES_DIRS, so
the copies are served instead of the originals; Horilla's files are not edited.

Run it again after every Horilla update, then commit the result:
    python manage.py bevy_ui_build
    python manage.py bevy_ui_build --check   # fails if the copies are out of date
"""

from pathlib import Path

from django.contrib.staticfiles import finders
from django.core.management.base import BaseCommand, CommandError

from bevy_ui.palette import recolor

OUT = Path(__file__).resolve().parents[2] / "recolored"

FILES = [
    "horilla_theme/assets/css/global.css",
    "horilla_theme/assets/css/v1_styles.css",
    "horilla_theme/assets/css/dark.css",
    "horilla_theme/assets/css/tailwind.css",
    "build/css/style.min.css",
    "report/css/pivot_explorer.css",
    "index/index.js",
    "cbv/employee_view/actions.js",
    "horilla_theme/assets/js/tailwind.config.js",
]


def original(path):
    for candidate in finders.find(path, find_all=True) or []:
        if OUT not in Path(candidate).resolve().parents:
            return Path(candidate)
    return None


class Command(BaseCommand):
    help = "Rebuild Bevy-coloured copies of Horilla's stylesheets in bevy_ui/recolored/."

    def add_arguments(self, parser):
        parser.add_argument("--check", action="store_true", help="Only check that the copies are up to date.")

    def handle(self, *args, check=False, **options):
        stale, missing = [], []
        for rel in FILES:
            src = original(rel)
            if src is None:
                missing.append(rel)
                continue
            new = recolor(src.read_text(encoding="utf-8"))
            dest = OUT / rel
            if check:
                if not dest.exists() or dest.read_text(encoding="utf-8") != new:
                    stale.append(rel)
                continue
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(new, encoding="utf-8")
            self.stdout.write(f"recoloured {rel}")
        # copies of files no longer in FILES would keep shadowing Horilla's originals
        listed = {OUT / rel for rel in FILES}
        obsolete = sorted(str(p.relative_to(OUT)) for p in OUT.rglob("*") if p.is_file() and p not in listed)
        if obsolete and not check:
            for rel in obsolete:
                (OUT / rel).unlink()
                self.stdout.write(f"removed obsolete copy {rel}")
            obsolete = []
        problems = []
        if missing:
            problems.append(
                "Horilla file not found (renamed or removed? update FILES and delete its copy): " + ", ".join(missing)
            )
        if stale:
            problems.append("Out of date, run bevy_ui_build: " + ", ".join(stale))
        if obsolete:
            problems.append("Obsolete copies, run bevy_ui_build: " + ", ".join(obsolete))
        if problems:
            raise CommandError(" | ".join(problems))
