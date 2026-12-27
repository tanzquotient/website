from .group_definition import GroupDefinition
from .predicates import *


class GroupDefinitions:
    ALL_TEACHERS = GroupDefinition(name="All teachers", predicate=is_teacher)
    CURRENT_TEACHERS = GroupDefinition(
        name="Current teachers", predicate=is_current_teacher
    )
    ACTIVE_TEACHERS = GroupDefinition(name="Active teachers")
    BOARD_MEMBERS = GroupDefinition(name="Board members", predicate=is_board_member)
    NEWSLETTER = GroupDefinition(name="Newsletter", predicate=newsletter)
    GET_INVOLVED = GroupDefinition(name="Want to get involved", predicate=get_involved)

    # members and permissions (courses.view_teacher_salaries) are set in the admin
    VSETH_FINANCE = GroupDefinition(name="VSETH Finanzen")

    DEFINITIONS = [
        ALL_TEACHERS,
        CURRENT_TEACHERS,
        ACTIVE_TEACHERS,
        BOARD_MEMBERS,
        NEWSLETTER,
        GET_INVOLVED,
        VSETH_FINANCE,
    ]

    @classmethod
    def automatic_names(cls) -> set[str]:
        """Groups whose members are set by a group update, not by hand."""
        return {
            definition.name
            for definition in cls.DEFINITIONS
            if not definition.is_manual()
        } | {cls.ACTIVE_TEACHERS.name}
