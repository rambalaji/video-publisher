"""The platforms an approved reel can be posted to. Imports nothing, so every module can share it."""
FACEBOOK = "facebook"
INSTAGRAM = "instagram"
YOUTUBE = "youtube"
ALL_PLATFORMS = (FACEBOOK, INSTAGRAM, YOUTUBE)  # also the order they are posted in
# How long a reel may be on each platform. Facebook Reels takes 3 to 90 seconds; YouTube Shorts take up to 180.
# A channel is held to the tightest of its own platforms, and its max_seconds can only tighten that further.
REEL_MIN_SECONDS, REEL_MAX_SECONDS = 3, 90  # REEL_MAX_SECONDS: the tightest of all platforms
YOUTUBE_MAX_SECONDS = 180
PLATFORM_MAX_SECONDS = {FACEBOOK: REEL_MAX_SECONDS, INSTAGRAM: REEL_MAX_SECONDS, YOUTUBE: YOUTUBE_MAX_SECONDS}


def reel_max_seconds(platforms) -> int:
    """The longest reel every one of these platforms takes. Fails loudly on no platforms or an unknown one."""
    if not platforms:
        raise ValueError("no platforms, so no reel length limit")
    return min(PLATFORM_MAX_SECONDS[platform] for platform in platforms)


# Who can see a YouTube upload. Unlisted (the default) never reaches the Shorts feed; public does. Private is not
# offered: a private upload is seen by no one, so an Approve would publish nothing.
YOUTUBE_UNLISTED, YOUTUBE_PUBLIC = "unlisted", "public"
YOUTUBE_PRIVACIES = (YOUTUBE_UNLISTED, YOUTUBE_PUBLIC)
