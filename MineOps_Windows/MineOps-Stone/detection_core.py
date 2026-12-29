"""State transitions and crop helpers, independent of the detector runtime."""
from dataclasses import dataclass


@dataclass
class Presence:
    required_hits: int = 2
    clear_seconds: float = 1.0
    state: str = 'unknown'
    hits: int = 0
    absent_since: float | None = None

    def reset(self):
        self.state, self.hits, self.absent_since = 'unknown', 0, None

    def observe(self, detected, now):
        old = self.state
        if detected:
            self.hits += 1
            self.absent_since = None
            if self.hits >= self.required_hits:
                self.state = 'present'
            elif self.state != 'present':
                self.state = 'unknown'
        else:
            self.hits = 0
            if self.absent_since is None:
                self.absent_since = now
            if now - self.absent_since >= self.clear_seconds:
                self.state = 'absent'
        return self.state, self.state == 'present' and old != 'present'


def crop_bounds(roi, width, height):
    x, y, w, h = roi
    if not all(0 <= value <= 1 for value in roi) or w <= 0 or h <= 0 or x + w > 1.000001 or y + h > 1.000001:
        raise ValueError('ROI must be normalized x y width height within the image')
    x0, y0 = round(x * width), round(y * height)
    x1, y1 = min(width, round((x+w)*width)), min(height, round((y+h)*height))
    if x1 <= x0 or y1 <= y0:
        raise ValueError('ROI is too small')
    return x0, y0, x1, y1
