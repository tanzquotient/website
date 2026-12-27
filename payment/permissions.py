def can_view_finance_data(user) -> bool:
    """Salaries, revenue and data such as AHV numbers and IBANs."""
    return user.has_perm("courses.view_finance_data")


def can_complete_courses(user) -> bool:
    return user.has_perm("payment.change_payment") or user.has_perm(
        "courses.change_lessonoccurrence"
    )


def can_view_offering_finance(user) -> bool:
    return user.has_perm("payment.change_payment") or can_view_finance_data(user)
