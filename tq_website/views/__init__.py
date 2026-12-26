from .general import WellKnownRedirectView, require_metrics_auth
from .oidc import (
    EduIdLoginView,
    oidc_callback_view,
    oidc_change_account_view,
    oidc_login_view,
)
