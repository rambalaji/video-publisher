"""The platforms an approved reel can be posted to. Imports nothing, so every module can share it."""
FACEBOOK = "facebook"
INSTAGRAM = "instagram"
YOUTUBE = "youtube"
ALL_PLATFORMS = (FACEBOOK, INSTAGRAM, YOUTUBE)  # also the order they are posted in
# How long a reel may be on every platform above: Facebook Reels' 3 to 90 seconds is the tightest. A channel's
# max_seconds can only tighten the upper end.
REEL_MIN_SECONDS, REEL_MAX_SECONDS = 3, 90
