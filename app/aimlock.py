"""Aim lock: keep aiming at the same spot in the world while the screen shakes or the camera drifts.

A picture of the view is remembered when the macro starts. Before a cast the scenery in the current view
is matched against it, which says where the spot you aimed at has gone to on screen. Only pictures are
read here; the caller moves the mouse."""
import cv2
import numpy as np

WIDTH = 960                      # matching is done on a half-size picture: enough detail, much faster
TILE_W, TILE_H = 64, 48          # size of each patch of scenery (half-size pixels)
REACH = 120                      # how far a patch is searched for (half-size pixels, so 240 on screen)
MAX_TILES = 60
MIN_AGREE = 7                    # patches that must agree before a new position is believed
MIN_SCORE = 0.40                 # how alike a patch must look to get a vote
MAX_SCALE = 0.25                 # a bigger zoom change than this means it matched the wrong thing
MAX_ROLL = 20.0                  # degrees
# When the plain picture doesn't match, it is tried again (turned, resized). Turned: from above, turning the
# camera makes the ground spin around your character. Resized: walking away makes everything look smaller.
TRIES = ((0, 1.0), (0, 0.93), (0, 1.08), (0, 0.87), (0, 1.16), (-7, 1.0), (7, 1.0), (-14, 1.0), (14, 1.0))
SURE = 14                        # this many patches agreeing is certain: no need to try the other ways
# parts of the window that don't move with the world, as fractions (left, top, right, bottom)
FIXED = ((0.0, 0.0, 1.0, 0.08),          # Roblox buttons
         (0.0, 0.74, 1.0, 1.0),          # health, mana, hotbar
         (0.0, 0.08, 0.28, 0.36),        # chat
         (0.0, 0.45, 0.14, 0.55),        # party button
         (0.34, 0.08, 0.66, 0.23),       # enemy name and health
         (0.87, 0.36, 1.0, 0.60),        # minimap
         (0.42, 0.36, 0.58, 0.66))       # your character, which stays put on screen


class AimLock:
    """The view is cut into patches. Each is looked for in the new picture, and the movement most of them
    agree on wins, so enemies, spell effects and flashes that move on their own are outvoted.

    With walking=True it answers a narrower question - how far have you been moved? - and only believes
    changes that walking with a still camera could cause, because a wrong answer would move your character."""

    def __init__(self, walking=False):
        self.walking = walking
        self.ref = None
        self._clahe = cv2.createCLAHE(2.5, (8, 8))

    def _edges(self, img):
        """Outlines only: they survive darkness, red combat tint and glow better than colours do.
        For aiming, faint detail is boosted so dark scenes still work. For walking it is dropped instead: dim
        scenes have faint rings that stay put on screen and would say "you haven't moved"."""
        k = WIDTH / float(img.shape[1])
        small = cv2.resize(img, (WIDTH, max(1, int(img.shape[0] * k))), interpolation=cv2.INTER_AREA)
        blur = 11 if self.walking else 5
        gray = cv2.GaussianBlur(cv2.cvtColor(small, cv2.COLOR_BGR2GRAY), (blur, blur), 0)
        if not self.walking:
            gray = self._clahe.apply(gray)
        gray = gray.astype(np.float32)
        strength = cv2.magnitude(cv2.Sobel(gray, cv2.CV_32F, 1, 0), cv2.Sobel(gray, cv2.CV_32F, 0, 1))
        if self.walking:
            strength = np.maximum((strength - 4.0) * 16.0, 0.0)
        return np.minimum(strength, 160.0), k

    @staticmethod
    def _mask(shape):
        h, w = shape
        mask = np.full((h, w), 255, np.uint8)
        for l, t, r, b in FIXED:
            mask[int(t * h):int(b * h), int(l * w):int(r * w)] = 0
        return mask

    def remember(self, img):
        """Remember the view you aimed in. False when there is too little scenery to lock on to."""
        edges, k = self._edges(img)
        mask = self._mask(edges.shape)
        h, w = edges.shape
        tiles = []
        for y in range(0, h - TILE_H, TILE_H * 3 // 4):
            for x in range(0, w - TILE_W, TILE_W * 3 // 4):
                if mask[y:y + TILE_H, x:x + TILE_W].all():
                    detail = float(edges[y:y + TILE_H, x:x + TILE_W].std())
                    if detail > 3.0:
                        tiles.append((detail, x, y))
        tiles = sorted(tiles, reverse=True)[:MAX_TILES]
        if len(tiles) < MIN_AGREE * 2:
            self.ref = None
            return False
        self.ref = (edges, k, [(x, y) for _, x, y in tiles])
        self._turned, self._last_try = {}, (0, 1.0)
        return True

    @staticmethod
    def _find(area, patch):
        """Where the patch is in the area: searched small first (quick), then exactly around the best places."""
        small = cv2.matchTemplate(cv2.resize(area, None, fx=0.5, fy=0.5, interpolation=cv2.INTER_AREA),
                                  cv2.resize(patch, None, fx=0.5, fy=0.5, interpolation=cv2.INTER_AREA),
                                  cv2.TM_CCOEFF_NORMED)
        best, where = -1.0, (0, 0)
        for _ in range(2):
            _, _, _, (sx, sy) = cv2.minMaxLoc(small)
            x0, y0 = max(0, sx * 2 - 4), max(0, sy * 2 - 4)
            window = area[y0:y0 + patch.shape[0] + 8, x0:x0 + patch.shape[1] + 8]
            if window.shape[0] >= patch.shape[0] and window.shape[1] >= patch.shape[1]:
                _, score, _, (lx, ly) = cv2.minMaxLoc(cv2.matchTemplate(window, patch, cv2.TM_CCOEFF_NORMED))
                if score > best:
                    best, where = score, (x0 + lx, y0 + ly)
            small[max(0, sy - 3):sy + 4, max(0, sx - 3):sx + 4] = -1.0
        return best, where

    def _turned_ref(self, turn, size=1.0):
        """(remembered outlines turned / resized around the character, that change as a 3x3 matrix)."""
        key = (turn, size)
        if key not in self._turned:
            edges = self.ref[0]
            h, w = edges.shape
            spin = cv2.getRotationMatrix2D((w / 2.0, h / 2.0), turn, size)
            changed = edges if key == (0, 1.0) else cv2.warpAffine(edges, spin, (w, h))
            self._turned[key] = (changed, np.vstack([spin, [0, 0, 1]]))
        return self._turned[key]

    def _match(self, ref, edges):
        """2x3 matrix from the outlines `ref` to `edges` if enough patches agree on one, else None."""
        h, w = edges.shape
        src, dst = [], []
        for x, y in self.ref[2]:
            x0, y0 = max(0, x - REACH), max(0, y - REACH)
            area = edges[y0:min(h, y + TILE_H + REACH), x0:min(w, x + TILE_W + REACH)]
            patch = ref[y:y + TILE_H, x:x + TILE_W]
            if float(patch.std()) <= 3.0:                # turned out of the picture
                continue
            score, loc = self._find(area, patch)
            if score >= MIN_SCORE:
                src.append((x + TILE_W / 2, y + TILE_H / 2))
                dst.append((x0 + loc[0] + TILE_W / 2, y0 + loc[1] + TILE_H / 2))
        if len(src) < MIN_AGREE:
            return None
        matrix, inliers = cv2.estimateAffinePartial2D(np.float32(src), np.float32(dst), ransacReprojThreshold=3.0,
                                                      maxIters=4000, confidence=0.999)
        if matrix is None or int(inliers.sum()) < max(MIN_AGREE, int(0.2 * len(src))):
            return None
        return matrix, int(inliers.sum())

    def _overlap(self, matrix, edges):
        """How well the whole remembered picture lines up with this one under the matrix (-1..1). Patches can
        be fooled by a long straight ledge, which looks the same anywhere along it; the whole picture isn't."""
        h, w = edges.shape
        warped = cv2.warpAffine(self.ref[0], np.float32(matrix), (w, h))
        inside = cv2.warpAffine(np.full((h, w), 255, np.uint8), np.float32(matrix), (w, h), flags=cv2.INTER_NEAREST)
        use = (self._mask((h, w)) > 0) & (inside > 0)
        if use.sum() < 0.1 * h * w:
            return -1.0
        a, b = warped[use], edges[use]
        a, b = a - a.mean(), b - b.mean()
        norm = float(np.sqrt((a * a).sum() * (b * b).sum()))
        return float((a * b).sum()) / norm if norm > 0 else -1.0

    @staticmethod
    def _like_walking(matrix, shape):
        """True when the change is what walking does with a still camera: no turning, and the view shrinks a
        little as you move back (ground slides up the screen) and grows as you move forward."""
        h, w = shape
        cx, cy = w / 2.0, h / 2.0
        dy = (matrix[1, 0] * cx + matrix[1, 1] * cy + matrix[1, 2] - cy) * 991.0 / h
        scale = float(np.hypot(matrix[0, 0], matrix[1, 0]))
        roll = float(np.degrees(np.arctan2(matrix[1, 0], matrix[0, 0])))
        return abs(roll) <= 3.0 and abs(scale - (1.0 + 0.0005 * dy)) <= 0.028

    def movement(self, img):
        """2x3 matrix taking a point of the remembered window to the same spot now (window pixels),
        or None when the view can't be matched well enough to trust."""
        if self.ref is None or img is None or not img.size:
            return None
        edges, _ = self._edges(img)
        if edges.shape != self.ref[0].shape:
            return None
        # what worked last time first; unless that is certain, try the rest and believe the best supported.
        # For walking, where a wrong answer moves your character, every way is tried and the whole picture judges
        best = None
        tries = [t for t in TRIES if not (self.walking and t[0])]        # a turned view is never walking
        for attempt in sorted(tries, key=lambda t: t != self._last_try):
            ref, spin = self._turned_ref(*attempt)
            matched = self._match(ref, edges)
            if matched is None:
                continue
            matrix, agree = matched
            total = (np.vstack([matrix, [0, 0, 1]]) @ spin)[:2]
            scale = float(np.hypot(total[0, 0], total[1, 0]))
            roll = float(np.degrees(np.arctan2(total[1, 0], total[0, 0])))
            if abs(scale - 1.0) > MAX_SCALE or abs(roll) > MAX_ROLL:
                continue
            if self.walking and not self._like_walking(total, edges.shape):
                continue
            if self.walking:
                score = self._overlap(total, edges)
                if score < 0.35 and agree < 20:      # weak on both counts: better not to walk on it
                    continue
            else:
                score = agree
            if best is None or score > best[0]:
                best = (score, total, attempt)
            if score >= 0.7 if self.walking else agree >= SURE:          # certain: no need to try the rest
                break
        if best is None:
            return None
        _, total, self._last_try = best
        total[:, 2] /= self.ref[1]                   # half-size pixels back to window pixels
        return total

    @staticmethod
    def moved_point(matrix, x, y, size):
        """Where (x, y) went, kept inside the game view (never onto the HUD or outside the window)."""
        w, h = size
        nx = matrix[0, 0] * x + matrix[0, 1] * y + matrix[0, 2]
        ny = matrix[1, 0] * x + matrix[1, 1] * y + matrix[1, 2]
        return (int(round(min(max(nx, 0.03 * w), 0.97 * w))),
                int(round(min(max(ny, 0.09 * h), 0.73 * h))))
