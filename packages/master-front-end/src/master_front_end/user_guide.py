"""Where the suite's bundled guided tour lives; each client opens it with its own error dialog."""

from pathlib import Path


TOUR_PATH = Path(__file__).resolve().parent / "assets" / "guided-tour.html"
