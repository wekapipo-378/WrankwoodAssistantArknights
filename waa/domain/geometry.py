"""Multi-anchor viewport geometry contract (16:9 & 16:10, UI 100%).

Zero Win32 / OpenCV / IO dependencies. No module-level mutable scaling state.
"""

from __future__ import annotations

from dataclasses import dataclass

REF_WIDTH = 1920.0
REF_HEIGHT = 1080.0


@dataclass(frozen=True)
class ViewportGeometry:
    client_left: int
    client_top: int
    client_w: int
    client_h: int
    content_x: int
    content_y: int
    content_w: int
    content_h: int

    @property
    def vscale(self) -> float:
        """Vertical UI anchor scale: 1.0 on 16:9, ~0.9 on stretched 16:10."""
        return (self.content_w / REF_WIDTH) * (REF_HEIGHT / max(1, self.content_h))

    @property
    def aspect(self) -> float:
        return self.content_w / max(1, self.content_h)

    def content_px_to_screen(self, x: float, y: float) -> tuple[int, int]:
        return (
            self.client_left + self.content_x + int(round(x)),
            self.client_top + self.content_y + int(round(y)),
        )

    def map_ratio_to_screen(self, rx: float, ry: float) -> tuple[int, int]:
        """Linearly map normalized map/content ratio (rx, ry) to screen pixels."""
        return self.content_px_to_screen(rx * self.content_w, ry * self.content_h)

    def ui_bottom_ref_to_content_px(
        self, x_ref: float, y_ref: float
    ) -> tuple[int, int]:
        """Map 1920x1080 bottom-anchored UI reference coordinates to content pixels."""
        sx = self.content_w / REF_WIDTH
        x = int(round(x_ref * sx))
        y = int(round(self.content_h - (REF_HEIGHT - y_ref) * sx))
        return (
            max(0, min(self.content_w, x)),
            max(0, min(self.content_h, y)),
        )

    def ui_bottom_ratio_to_screen(self, rx: float, ry: float) -> tuple[int, int]:
        """Map bottom-anchored 16:9 ratio (rx, ry) to screen pixels using vscale."""
        ry_adj = 1.0 - (1.0 - ry) * self.vscale
        return self.map_ratio_to_screen(rx, ry_adj)

    def ui_bottom_box_ref_to_content(
        self, x0: float, y0: float, x1: float, y1: float
    ) -> tuple[int, int, int, int]:
        """Map 1920x1080 bottom-anchored ROI box to clamped content pixel box."""
        if self.content_w <= 0 or self.content_h <= 0:
            return (0, 0, 0, 0)
        bx0, by0 = self.ui_bottom_ref_to_content_px(x0, y0)
        bx1, by1 = self.ui_bottom_ref_to_content_px(x1, y1)
        bx0 = max(0, min(self.content_w - 1, bx0))
        by0 = max(0, min(self.content_h - 1, by0))
        bx1 = max(bx0 + 1, min(self.content_w, bx1))
        by1 = max(by0 + 1, min(self.content_h, by1))
        return bx0, by0, bx1, by1

    def ui_top_ref_to_content_px(
        self, x_ref: float, y_ref: float
    ) -> tuple[int, int]:
        """Map 1920x1080 top-anchored UI reference coordinates to content pixels."""
        sx = self.content_w / REF_WIDTH
        x = int(round(x_ref * sx))
        y = int(round(y_ref * sx))
        return (
            max(0, min(self.content_w, x)),
            max(0, min(self.content_h, y)),
        )

    def ui_top_box_ref_to_content(
        self, x0: float, y0: float, x1: float, y1: float
    ) -> tuple[int, int, int, int]:
        """Map 1920x1080 top-anchored ROI box to clamped content pixel box."""
        if self.content_w <= 0 or self.content_h <= 0:
            return (0, 0, 0, 0)
        bx0, by0 = self.ui_top_ref_to_content_px(x0, y0)
        bx1, by1 = self.ui_top_ref_to_content_px(x1, y1)
        bx0 = max(0, min(self.content_w - 1, bx0))
        by0 = max(0, min(self.content_h - 1, by0))
        bx1 = max(bx0 + 1, min(self.content_w, bx1))
        by1 = max(by0 + 1, min(self.content_h, by1))
        return bx0, by0, bx1, by1

    def with_client_origin(self, left: int, top: int) -> ViewportGeometry:
        return ViewportGeometry(
            client_left=int(left),
            client_top=int(top),
            client_w=self.client_w,
            client_h=self.client_h,
            content_x=self.content_x,
            content_y=self.content_y,
            content_w=self.content_w,
            content_h=self.content_h,
        )

    @classmethod
    def from_16_9(
        cls,
        w: int = 1920,
        h: int = 1080,
        left: int = 0,
        top: int = 0,
    ) -> ViewportGeometry:
        return cls(
            client_left=int(left),
            client_top=int(top),
            client_w=int(w),
            client_h=int(h),
            content_x=0,
            content_y=0,
            content_w=int(w),
            content_h=int(h),
        )
