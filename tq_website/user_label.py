def user_label(user) -> str:
    """Name and email, to tell apart people with the same name."""
    name = user.get_full_name()
    if not name:
        return user.email or user.get_username()
    return f"{name} ({user.email})" if user.email else name
