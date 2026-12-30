"""The one base error. Every refusal the package raises subclasses it, so a desk can catch them all together."""


class Refused(Exception):
    """The request breaks a rule; nothing was posted. The message names the rule, never a credential or the video's
    words."""
