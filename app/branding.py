"""Name, colours and icon of this copy of the macro, plus the credits for the original project.

Users can personalise the name / accent colours / icon in Settings > Personalize (stored under
"branding" in settings.json). The original attribution below is always shown in About.
"""
APP_NAME = "yeahhvere's Clover Macro"
VERSION = "1.9.4"                  # this copy's own number: raise it with every change (see CHANGELOG.md).
                                 # main.VERSION stays the original's, which the update check compares.
FORK = True                      # this copy has its own changes: upstream updates must not overwrite app/
BASED_ON = "VunVun's Macro v6.5.2"
ORIGINAL_AUTHOR = "Vunoxoulia (VunVun)"
ORIGINAL_REPO = "https://github.com/Vunoxoulia/Clover-Retribution-Macro-App"
CREDITS = (f"Based on {BASED_ON} by {ORIGINAL_AUTHOR} - {ORIGINAL_REPO}. "
           "Original routes, templates, dialogue logic and Library/Mining/Fishing/Skill/Event macros by the "
           "original author; detection, capture and launcher rework in this copy.")

DEFAULTS = {"app_name": APP_NAME, "accent": "#1f9d55", "accent_hover": "#187a43", "gold": "#e6b84f",
            "charcoal": "#14181a", "icon": ""}


def get(settings=None):
    """Effective branding dict (defaults + the user's choices)."""
    out = dict(DEFAULTS)
    try:
        if settings is None:
            from settings import SpatialSettings
            settings = SpatialSettings()
        user = settings.get("branding") or {}
        out.update({k: v for k, v in user.items() if k in DEFAULTS and v not in (None, "")})
    except Exception:
        pass
    return out


def app_name(settings=None):
    return get(settings)["app_name"] or APP_NAME
