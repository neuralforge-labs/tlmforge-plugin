"""
Is this Skill invocation the feature-development recipe?

Expressed as a property of the name, never as a literal, because the literal is not stable.
`mark_skill_invoked.py` and `transcript.py` each hard-coded ONE fully-qualified spelling under
the old marketplace namespace. The public client build papered over that with a build-time
`sed` rewrite plus a fail-closed grep — which works, but means the source is wrong on its own
and correct only after a transform, and a second alias (`build`) needed a second rewrite rule.

Matching on the shape of the name instead makes the source correct as written, so the client
build has nothing to rewrite.

NOTE: do not write the old fully-qualified literal anywhere in this package — the client build
greps `hooks/` for it and fails closed, which is the check that keeps stale references out.

Namespace is matched loosely (any `tlmforge*` marketplace directory) and the skill NAME strictly
(whole-component match against a known set), so a rename of the install does not break detection
while an unrelated skill in our own namespace still cannot stamp the marker.
"""

# Both names route to the same methodology; `build` is the alias the plugin ships today.
RECIPE_SKILL_NAMES = frozenset({"build", "feature-development"})

_NAMESPACE_PREFIX = "tlmforge"


def is_recipe_skill(skill) -> bool:
    """True if `skill` names the feature-development recipe, under any tlmforge namespace."""
    if not isinstance(skill, str):
        return False
    value = skill.strip().lower()
    if not value:
        return False

    if ":" in value:
        namespace, _, name = value.partition(":")
        # Whole-component match on the namespace too: "nottlmforge:build" must not pass.
        if namespace != _NAMESPACE_PREFIX and not namespace.startswith(_NAMESPACE_PREFIX + "-"):
            return False
    else:
        name = value

    return name in RECIPE_SKILL_NAMES
