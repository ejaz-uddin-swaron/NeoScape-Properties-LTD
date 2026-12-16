import logging
from django.core.management.base import BaseCommand
from django.utils import timezone
from django.core.mail import send_mail
from django.conf import settings
from bookings_app.models import RentSchedule
from bookings_app.services.rent_reminders import get_candidate_due_dates, is_cycle_paid

logger = logging.getLogger(__name__)

class Command(BaseCommand):
    help = 'Sends email reminders for upcoming or overdue rent payments.'

    def handle(self, *args, **options):
        today = timezone.localdate()
        schedules = RentSchedule.objects.filter(status='active').prefetch_related('payment_history')
        
        emails_sent = 0
        sent_cycles = set()

        for schedule in schedules:
            # Identify the recipient
            recipient_email = schedule.tenant_email
            if schedule.tenant_user and schedule.tenant_user.email:
                recipient_email = schedule.tenant_user.email

            payments = list(schedule.payment_history.all())

            for due_date in get_candidate_due_dates(schedule.due_day, today):
                if due_date < schedule.start_date:
                    continue
                if schedule.end_date and due_date > schedule.end_date:
                    continue

                days_until_due = (due_date - today).days

                # Determine if we should send a reminder today
                # We send on exactly 5 days before, 1 day before, and 1 day overdue
                if days_until_due not in (5, 1, -1):
                    continue

                cycle_key = (schedule.id, due_date)
                if cycle_key in sent_cycles:
                    continue

                if is_cycle_paid(payments, due_date):
                    continue

                if not recipient_email:
                    self.stdout.write(self.style.WARNING(f"Skipping schedule {schedule.id}: No email address found."))
                    continue

                # Prepare the email
                status_text = "OVERDUE" if days_until_due < 0 else "UPCOMING"
                subject = f"[{status_text}] Rent Reminder: {schedule.room_name}"
                
                if days_until_due < 0:
                    body = (
                        f"Dear {schedule.tenant_name},\n\n"
                        f"This is a reminder that your rent for {schedule.room_name} was due on {due_date.strftime('%B %d, %Y')}.\n"
                        f"Amount Due: £{schedule.monthly_rent}\n\n"
                        f"Please log in to your tenant dashboard to review your schedule or contact management immediately.\n\n"
                        f"Thank you,\nNeoScape Properties Management"
                    )
                else:
                    body = (
                        f"Dear {schedule.tenant_name},\n\n"
                        f"This is a friendly reminder that your rent for {schedule.room_name} is due on {due_date.strftime('%B %d, %Y')}.\n"
                        f"Amount Due: £{schedule.monthly_rent}\n\n"
                        f"Please log in to your tenant dashboard to review your schedule.\n\n"
                        f"Thank you,\nNeoScape Properties Management"
                    )

                try:
                    send_mail(
                        subject,
                        body,
                        settings.EMAIL_HOST_USER or 'noreply@neoscape.com',
                        [recipient_email],
                        fail_silently=False,
                    )
                    sent_cycles.add(cycle_key)
                    emails_sent += 1
                    self.stdout.write(self.style.SUCCESS(f"Sent reminder for {schedule.room_name} to {recipient_email}"))
                except Exception as e:
                    self.stdout.write(self.style.ERROR(f"Failed to send email to {recipient_email}: {str(e)}"))
                    logger.error(f"Rent reminder email failed for {schedule.id}: {str(e)}")

        self.stdout.write(self.style.SUCCESS(f'Finished sending {emails_sent} rent reminder emails.'))
