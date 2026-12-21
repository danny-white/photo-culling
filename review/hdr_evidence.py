"""Derive overlays and 1:1 inspection targets from downsampled fusion weights."""
import numpy as np
from PIL import Image
from scipy.ndimage import uniform_filter

from review.hdr_render import asset_dir


def target(field):
    if field.max() < .01:
        return None
    h, w = field.shape
    local = uniform_filter(field, size=max(3, min(h,w)//14), mode="constant")
    y, x = np.unravel_index(local.argmax(), local.shape)
    return [round((x+.5)/w, 5), round((y+.5)/h, 5)]


def overlay(path, layers):
    # Composite the strongest contributor. Give protected pixels a distinct color.
    out = np.zeros((*layers[0][0].shape, 4), dtype=np.uint8)
    for weight, color in layers:
        alpha = np.clip(weight * 186, 0, 186).astype(np.uint8)
        use = (alpha > 15) & (alpha >= out[...,3])
        out[use,:3] = color
        out[use,3] = alpha[use]
    Image.fromarray(out).save(path, compress_level=3)


def summarize(evidence, key, excluded):
    recovered, shadows, protected, clipped, deep, lost, stops, dark = np.concatenate(evidence, axis=1)
    directory = asset_dir(key)
    overlay(directory / "map.png", [(dark,(255,121,34)),(shadows,(41,197,255)),(protected,(183,104,255))])
    overlay(directory / "clipped.png", [(deep,(55,116,255)), (clipped,(255,54,54)), (lost,(255,34,133))])
    def pct(x):
        return round(float(x.mean()*100), 3)
    useful = (shadows > .2) & (stops > .25)
    return dict(key=key, recovered_pct=pct(recovered), clipped_pct=pct(clipped),
                remaining_pct=pct(lost), shadow_pct=pct(useful),
                shadow_stops=round(float(np.median(stops[useful])), 1) if useful.any() else 0,
                protected_pct=pct(protected), excluded_count=len(excluded),
                highlights=target(recovered), shadows=target(stops * useful),
                motion=target(protected), remaining=target(lost))
