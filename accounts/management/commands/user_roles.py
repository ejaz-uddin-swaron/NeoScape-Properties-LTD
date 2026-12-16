"""
Operator tooling for roles (requires shell access to the server, i.e. trusted).

    python manage.py user_roles list [--role admin]
    python manage.py user_roles set <user> <role>

<user> may be a Django user id, username (Supabase UUID) or email.

Use `list --role admin` after deploying the privilege-escalation fix to audit
admin accounts that may have been self-assigned via signup metadata.
"""

from django.contrib.auth.models import User
from django.core.management.base import BaseCommand, CommandError
from django.db.models import Q

from accounts.roles import VALID_ROLES, assign_role, get_user_role


class Command(BaseCommand):
    help = 'List or set user roles (operator-only).'

    def add_arguments(self, parser):
        sub = parser.add_subparsers(dest='action', required=True)

        list_parser = sub.add_parser('list', help='List users and their verified roles.')
        list_parser.add_argument('--role', choices=sorted(VALID_ROLES))

        set_parser = sub.add_parser('set', help="Set a user's role.")
        set_parser.add_argument('user')
        set_parser.add_argument('role', choices=sorted(VALID_ROLES))

    def handle(self, *args, **options):
        if options['action'] == 'list':
            return self._list(options.get('role'))
        return self._set(options['user'], options['role'])

    def _list(self, role):
        users = User.objects.select_related('client').order_by('id')
        rows = 0
        for user in users:
            user_role = get_user_role(user)
            if role and user_role != role:
                continue
            flags = []
            if user.is_superuser:
                flags.append('superuser')
            elif user.is_staff:
                flags.append('staff')
            self.stdout.write(
                f'{user.id}\t{user.email or "-"}\t{user.username}\t{user_role}'
                + (f'\t({", ".join(flags)})' if flags else '')
            )
            rows += 1
        self.stdout.write(self.style.NOTICE(f'{rows} user(s).'))

    def _set(self, identifier, role):
        lookup = Q(username=identifier) | Q(email__iexact=identifier)
        if identifier.isdigit():
            lookup |= Q(id=int(identifier))
        matches = list(User.objects.filter(lookup)[:2])
        if not matches:
            raise CommandError(f'No user matches {identifier!r}.')
        if len(matches) > 1:
            raise CommandError(f'{identifier!r} is ambiguous; use the numeric user id.')

        user = matches[0]
        assign_role(user, role, system=True)
        self.stdout.write(self.style.SUCCESS(f'User {user.id} ({user.email}) role set to {role}.'))
