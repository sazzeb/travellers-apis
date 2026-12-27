"""TravelWise transactional email designs, shared by SMTP and event producers."""

from dataclasses import dataclass
from email.message import EmailMessage
from html import escape
from urllib.parse import urlsplit


@dataclass(frozen=True)
class Template:
    category: str
    title: str
    body: str
    action: str = ""


TEMPLATES = {
    "signup": Template(
        "Account",
        "Verify your email.",
        "Open TravelWise using the link below, then enter this code to finish signing up.",
        "Open TravelWise",
    ),
    "email": Template("Account", "Your sign-in code", "Enter this code in TravelWise to continue."),
    "device-setup": Template(
        "Account",
        "Confirm device setup",
        "Enter this code only if you are setting up two-step verification in TravelWise. Never share it with anyone.",
    ),
    "welcome": Template(
        "Account",
        "Welcome aboard.",
        "Choose your interests to personalize your next trip.",
        "Choose interests",
    ),
    "magic_link": Template(
        "Account",
        "Sign in to TravelWise.",
        "Use this one-time link to continue planning your trip.",
        "Sign in",
    ),
    "password_reset": Template(
        "Account",
        "Reset your password.",
        "Use the link below to choose a new password.",
        "Reset password",
    ),
    "password_updated": Template(
        "Account", "Password updated.", "Your TravelWise password was changed.", "Review account"
    ),
    "new_signin": Template(
        "Account", "New sign-in detected.", "Review the sign-in details below.", "Review account"
    ),
    "booking_confirmed": Template(
        "Booking", "Your stay is confirmed.", "Keep this confirmation for check-in.", "View booking"
    ),
    "booking_changed": Template(
        "Booking",
        "Your booking changed.",
        "Review your updated reservation details.",
        "View updated booking",
    ),
    "booking_cancelled": Template(
        "Booking",
        "Booking cancelled.",
        "Keep the reservation reference for your records.",
        "View booking",
    ),
    "payment_received": Template(
        "Booking", "Payment received.", "Your payment details are below.", "View receipt"
    ),
    "refund": Template(
        "Booking",
        "Refund issued.",
        "Your refund has been sent to your original payment method.",
        "View refund",
    ),
    "payment_failed": Template(
        "Booking", "Payment needs attention.", "Review your payment details.", "Review payment"
    ),
    "local_pick": Template(
        "Trip updates",
        "A market for your morning.",
        "Explore this local recommendation.",
        "Explore market",
    ),
    "trip_update": Template(
        "Trip updates", "A new trip update", "Review the latest changes to your trip.", "View trip"
    ),
    "wishlist": Template(
        "Trip updates",
        "A destination fits your wishlist.",
        "Explore a destination matched to your interests.",
        "Explore destination",
    ),
    "itinerary": Template(
        "Trip updates",
        "Your trip itinerary",
        "Your itinerary is ready to review.",
        "View itinerary",
    ),
    "reminder": Template(
        "Trip updates",
        "Your walk is tomorrow.",
        "Check the meeting time and location below.",
        "View activity",
    ),
}


def render_email(sender, recipient, scenario, *, code=None, details=None, action_url=None):
    template = TEMPLATES[scenario]
    if scenario in {"email", "signup", "device-setup"}:
        if not isinstance(code, str) or not (len(code) == 8 and code.isascii() and code.isdigit()):
            raise ValueError("Expected an eight-digit verification code")
    elif code is not None:
        raise ValueError("Unexpected verification code")
    lines = [template.title, template.body]
    content = f"<h1>{template.title}</h1><p>{template.body}</p>"
    if code is not None:
        notice = "This code expires in 10 minutes. If you did not request it, ignore this email."
        lines.extend([code, notice])
        content += f'<p style="padding:16px;background:#f5efff;font:bold 30px monospace;letter-spacing:3px">{code}</p><p>{notice}</p>'
    for label, value in (details or {}).items():
        lines.append(f"{label}: {value}")
        content += f"<p><strong>{escape(str(label))}:</strong> {escape(str(value))}</p>"
    if action_url:
        url = urlsplit(action_url)
        local_app = scenario == "signup" and url.scheme == "http"
        if not template.action or not url.hostname or not (url.scheme == "https" or local_app):
            raise ValueError("Expected an HTTPS scenario action")
        lines.append(f"{template.action}: {action_url}")
        content += f'<p><a style="display:block;text-align:center;background:#8000ff;color:white;padding:12px" href="{escape(action_url, quote=True)}">{template.action}</a></p>'
    footer = "TravelWise / Traveler support"
    msg = EmailMessage()
    msg["From"], msg["To"], msg["Subject"] = sender, recipient, template.title
    msg.set_content("\n\n".join([*lines, footer]))
    msg.add_alternative(
        f"""<!doctype html><html lang="en"><body style="margin:0;background:#f6f5f8">
<table role="presentation" align="center" width="100%" cellspacing="0" cellpadding="0" style="max-width:600px;background:white;color:#21182d;font:16px Arial,sans-serif">
<tr><td style="padding:20px 32px;background:#8000ff;color:white"><strong>TravelWise</strong></td></tr>
<tr><td style="padding:32px"><small>{template.category.upper()}</small>{content}</td></tr>
<tr><td style="padding:20px 32px;background:#faf8fc">{footer}</td></tr></table></body></html>""",
        subtype="html",
    )
    return msg
