import logging
from django.conf import settings
from django.db.models import Prefetch
from django.utils import timezone
from rest_framework.views import APIView
from rest_framework.response import Response
from rest_framework import status
from rest_framework.permissions import IsAuthenticated
from rest_framework.throttling import UserRateThrottle
from rooms.permissions import IsAdmin, IsTenant, IsAdminOrTenant
from accounts.permissions import IsAdminOrTenantRole, IsAdminUserRole, IsOwnerOrAdmin
from accounts.roles import ROLE_CUSTOMER, ROLE_TENANT, assign_role, get_user_role, is_admin, is_owner, is_owner_or_admin
from rooms.models import Room
from .models import Booking, TenantAssignment, ChatChannel, ChatMessage, TenancyAgreement
from . import serializers
from .services.rent_reminders import get_candidate_due_dates, is_cycle_paid

logger = logging.getLogger(__name__)



class BookingsView(APIView):
    """
    Admin-only booking management.
    GET: retrieve all bookings.
    """
    permission_classes = [IsAdmin]

    def get(self, request):
        qs = Booking.objects.select_related('room', 'user').all()
        data = []
        for b in qs:
            data.append({
                'id': b.id,
                'userId': b.user.id if b.user else None,
                'username': b.user.username if b.user else 'Guest',
                'roomId': str(b.room.id),
                'checkIn': b.check_in.isoformat(),
                'checkOut': b.check_out.isoformat(),
                'guests': b.guests,
                'totalPrice': float(b.total_price),
                'status': b.status,
                'guestInfo': b.guest_info,
                'createdAt': b.created_at.isoformat(),
                'updatedAt': b.updated_at.isoformat(),
                'room': {
                    'id': str(b.room.id),
                    'name': b.room.name,
                    'location': b.room.location,
                }
            })
        return Response({'success': True, 'data': data})


class UpdateBookingStatusView(APIView):
    """Admin-only booking status update."""
    permission_classes = [IsAdmin]

    def patch(self, request, pk):
        status_val = request.data.get('status')
        if status_val not in ['pending', 'confirmed', 'cancelled', 'completed']:
            return Response({'success': False, 'error': 'Invalid status', 'status': 422}, status=422)

        try:
            b = Booking.objects.get(id=pk)
        except Booking.DoesNotExist:
            return Response({'success': False, 'error': 'Booking not found', 'status': 404}, status=404)

        b.status = status_val
        b.save(update_fields=['status', 'updated_at'])
        return Response({'success': True, 'data': {'id': b.id, 'status': b.status, 'updatedAt': b.updated_at.isoformat()}})


VALID_RENT_PAYMENT_STATUSES = frozenset({'pending', 'paid', 'partial', 'overdue'})


def _get_payment_history_prefetch(payment_status):
    """Build a Prefetch for payment_history, optionally filtered by effective status."""
    from .models import RentPayment

    if not payment_status:
        return 'payment_history'
    return Prefetch(
        'payment_history',
        queryset=RentPayment.objects.with_status(payment_status),
    )


class RentScheduleView(APIView):
    """Admin-only rent schedule management."""
    permission_classes = [IsAdmin]

    def get(self, request):
        from .models import RentSchedule
        payment_status = request.query_params.get('payment_status')
        if payment_status and payment_status not in VALID_RENT_PAYMENT_STATUSES:
            return Response({'success': False, 'error': 'Invalid payment_status'}, status=400)

        schedules = RentSchedule.objects.all().prefetch_related(
            _get_payment_history_prefetch(payment_status)
        )
        serializer = serializers.RentScheduleSerializer(schedules, many=True)
        return Response({'success': True, 'data': serializer.data})

    def post(self, request):
        from .models import RentSchedule
        serializer = serializers.RentScheduleCreateSerializer(data=request.data)
        if serializer.is_valid():
            schedule = serializer.save()
            return Response({'success': True, 'data': serializers.RentScheduleSerializer(schedule).data}, status=201)
        return Response({'success': False, 'error': serializer.errors}, status=400)


class RentScheduleDetailView(APIView):
    """Admin-only rent schedule detail, update, delete."""
    permission_classes = [IsAdmin]

    def get(self, request, pk):
        from .models import RentSchedule
        payment_status = request.query_params.get('payment_status')
        if payment_status and payment_status not in VALID_RENT_PAYMENT_STATUSES:
            return Response({'success': False, 'error': 'Invalid payment_status'}, status=400)

        try:
            schedule = RentSchedule.objects.prefetch_related(
                _get_payment_history_prefetch(payment_status)
            ).get(pk=pk)
            return Response({'success': True, 'data': serializers.RentScheduleSerializer(schedule).data})
        except RentSchedule.DoesNotExist:
            return Response({'success': False, 'error': 'Schedule not found', 'status': 404}, status=404)

    def put(self, request, pk):
        from .models import RentSchedule
        try:
            schedule = RentSchedule.objects.get(pk=pk)
            serializer = serializers.RentScheduleSerializer(schedule, data=request.data, partial=True)
            if serializer.is_valid():
                serializer.save()
                return Response({'success': True, 'data': serializer.data})
            return Response({'success': False, 'error': serializer.errors}, status=400)
        except RentSchedule.DoesNotExist:
            return Response({'success': False, 'error': 'Schedule not found', 'status': 404}, status=404)

    def delete(self, request, pk):
        from .models import RentSchedule
        try:
            schedule = RentSchedule.objects.get(pk=pk)
            schedule.delete()
            return Response({'success': True, 'message': 'Schedule deleted'})
        except RentSchedule.DoesNotExist:
            return Response({'success': False, 'error': 'Schedule not found', 'status': 404}, status=404)


class RentPaymentView(APIView):
    """Admin-only rent payment listing and recording."""
    permission_classes = [IsAdmin]

    def get(self, request, schedule_id):
        from .models import RentSchedule, RentPayment
        try:
            schedule = RentSchedule.objects.get(pk=schedule_id)
        except RentSchedule.DoesNotExist:
            return Response({'success': False, 'error': 'Schedule not found', 'status': 404}, status=404)

        status_filter = request.query_params.get('status')
        payments = RentPayment.objects.filter(schedule=schedule)
        if status_filter:
            if status_filter not in VALID_RENT_PAYMENT_STATUSES:
                return Response({'success': False, 'error': 'Invalid status'}, status=400)
            payments = payments.with_status(status_filter)

        return Response({'success': True, 'data': serializers.RentPaymentSerializer(payments, many=True).data})

    def post(self, request, schedule_id):
        from .models import RentSchedule, RentPayment
        try:
            schedule = RentSchedule.objects.get(pk=schedule_id)
        except RentSchedule.DoesNotExist:
            return Response({'success': False, 'error': 'Schedule not found', 'status': 404}, status=404)

        serializer = serializers.RentPaymentCreateSerializer(data=request.data)
        if serializer.is_valid():
            payment = serializer.save(schedule=schedule)
            return Response({'success': True, 'data': serializers.RentPaymentSerializer(payment).data}, status=201)
        return Response({'success': False, 'error': serializer.errors}, status=400)


class RentReminderView(APIView):
    """Admin-only rent due reminders."""
    permission_classes = [IsAdmin]

    def get(self, request):
        from .models import RentSchedule
        today = timezone.localdate()
        reminders = []
        seen_cycles = set()

        schedules = RentSchedule.objects.all().prefetch_related('payment_history')
        for schedule in schedules:
            if schedule.status != 'active':
                continue

            payments = list(schedule.payment_history.all())
            for due_date in get_candidate_due_dates(schedule.due_day, today):
                if due_date < schedule.start_date:
                    continue
                if schedule.end_date and due_date > schedule.end_date:
                    continue

                days_until_due = (due_date - today).days
                if not (-30 <= days_until_due <= 5):
                    continue

                cycle_id = (schedule.id, due_date)
                if cycle_id in seen_cycles or is_cycle_paid(payments, due_date):
                    continue

                seen_cycles.add(cycle_id)
                cycle_key = due_date.strftime('%Y-%m')
                reminders.append({
                    'id': f"rent-{schedule.id}-{cycle_key}",
                    'scheduleId': schedule.id,
                    'roomName': schedule.room_name,
                    'tenantName': schedule.tenant_name,
                    'dueDate': due_date.isoformat(),
                    'amount': float(schedule.monthly_rent),
                    'dismissed': False,
                })

        return Response({'success': True, 'data': reminders})


# ─── Tenant Assignment Views ──────────────────────────────────────────────────


class TenantAssignmentListView(APIView):
    """Admin: list and create tenant-room assignments."""
    permission_classes = [IsAdmin]

    def get(self, request):
        status_filter = request.query_params.get('status')
        qs = TenantAssignment.objects.select_related('tenant', 'room').all()
        if status_filter:
            qs = qs.filter(status=status_filter)
        serializer = serializers.TenantAssignmentSerializer(qs, many=True)
        return Response({'success': True, 'data': serializer.data})

    def post(self, request):
        serializer = serializers.TenantAssignmentCreateSerializer(data=request.data)
        if serializer.is_valid():
            assignment = serializer.save()
            # Auto-promote user to tenant role if they're still a customer.
            # request.user is a verified admin here (IsAdmin), so assign_role
            # authorises the change.
            try:
                if get_user_role(assignment.tenant) == ROLE_CUSTOMER:
                    assign_role(assignment.tenant, ROLE_TENANT, actor=request.user)
            except Exception:
                logger.exception(
                    "Failed to auto-promote user=%s to tenant role after assignment=%s",
                    assignment.tenant_id,
                    assignment.pk,
                )

            return Response({
                'success': True,
                'data': serializers.TenantAssignmentSerializer(assignment).data
            }, status=201)
        return Response({'success': False, 'error': serializer.errors}, status=400)


class TenantAssignmentDetailView(APIView):
    """Admin: update and delete tenant assignments."""
    permission_classes = [IsAdmin]

    def get(self, request, pk):
        try:
            assignment = TenantAssignment.objects.select_related('tenant', 'room').get(pk=pk)
            return Response({'success': True, 'data': serializers.TenantAssignmentSerializer(assignment).data})
        except TenantAssignment.DoesNotExist:
            return Response({'success': False, 'error': 'Assignment not found'}, status=404)

    def put(self, request, pk):
        try:
            assignment = TenantAssignment.objects.get(pk=pk)
            serializer = serializers.TenantAssignmentSerializer(assignment, data=request.data, partial=True)
            if serializer.is_valid():
                serializer.save()
                return Response({'success': True, 'data': serializer.data})
            return Response({'success': False, 'error': serializer.errors}, status=400)
        except TenantAssignment.DoesNotExist:
            return Response({'success': False, 'error': 'Assignment not found'}, status=404)

    def delete(self, request, pk):
        try:
            assignment = TenantAssignment.objects.get(pk=pk)
            assignment.delete()
            return Response({'success': True, 'message': 'Assignment deleted'})
        except TenantAssignment.DoesNotExist:
            return Response({'success': False, 'error': 'Assignment not found'}, status=404)


class MyAssignmentView(APIView):
    """Tenant: view own assignment (property, room, rent details)."""
    permission_classes = [IsAdminOrTenant]

    def get(self, request):
        assignments = TenantAssignment.objects.select_related('tenant', 'room').filter(
            tenant=request.user,
            status='active'
        )
        if not assignments.exists():
            return Response({'success': True, 'data': None, 'message': 'No active assignment found'})

        serializer = serializers.TenantAssignmentSerializer(assignments.first())
        # Also include room details
        assignment = assignments.first()
        from rooms.serializers import RoomSerializer
        room_data = RoomSerializer(assignment.room).data

        return Response({
            'success': True,
            'data': {
                'assignment': serializer.data,
                'room': room_data,
            }
        })


# ─── Tenant Rent Views ────────────────────────────────────────────────────────


def _auto_generate_payments(schedule):
    """
    Auto-generate pending RentPayment records for each month
    from the schedule's start_date up to the current month.
    Skips months that already have a payment record.
    Marks past-due pending payments as 'overdue'.
    """
    from .models import RentPayment
    from datetime import date
    import calendar

    today = timezone.localdate()
    start = schedule.start_date

    # Don't generate for non-active schedules
    if schedule.status != 'active':
        return

    # Sync any stale pending records whose due date has already passed
    RentPayment.objects.filter(
        schedule=schedule,
        status='pending',
        due_date__lt=today,
    ).update(status='overdue')

    # Walk month-by-month from start_date to the current month
    year, month = start.year, start.month
    while date(year, month, 1) <= today.replace(day=1):
        # Clamp due_day to the last day of the month
        last_day = calendar.monthrange(year, month)[1]
        due_day = min(schedule.due_day, last_day)
        due_date = date(year, month, due_day)

        # Only generate if no payment exists for this month yet
        exists = RentPayment.objects.filter(
            schedule=schedule,
            due_date__year=year,
            due_date__month=month
        ).exists()

        if not exists:
            payment_status = 'overdue' if due_date < today else 'pending'
            RentPayment.objects.create(
                schedule=schedule,
                due_date=due_date,
                amount=schedule.monthly_rent,
                status=payment_status,
            )

        # Advance to next month
        if month == 12:
            year += 1
            month = 1
        else:
            month += 1


class MyRentSchedulesView(APIView):
    """Tenant: view own rent schedules."""
    permission_classes = [IsAdminOrTenant]

    def get(self, request):
        from .models import RentSchedule
        payment_status = request.query_params.get('payment_status')
        if payment_status and payment_status not in VALID_RENT_PAYMENT_STATUSES:
            return Response({'success': False, 'error': 'Invalid payment_status'}, status=400)

        # Find schedules linked to this user directly, or by matching tenant name/email
        base_qs = RentSchedule.objects.filter(tenant_user=request.user)

        # Fallback: also match by email if no direct FK link
        if not base_qs.exists():
            base_qs = RentSchedule.objects.filter(tenant_email=request.user.email)

        # Auto-generate any missing monthly payment records
        for schedule in base_qs:
            _auto_generate_payments(schedule)

        # Re-fetch with fresh payment_history after generation and optional status filtering
        schedules = base_qs.prefetch_related(_get_payment_history_prefetch(payment_status))

        serializer = serializers.RentScheduleSerializer(schedules, many=True)
        return Response({'success': True, 'data': serializer.data})


class MyRentRemindersView(APIView):
    """Tenant: view own upcoming rent reminders."""
    permission_classes = [IsAdminOrTenant]

    def get(self, request):
        from .models import RentSchedule
        today = timezone.localdate()
        reminders = []
        seen_cycles = set()

        # Get schedules for this tenant
        schedules = RentSchedule.objects.filter(
            tenant_user=request.user
        ).prefetch_related('payment_history')

        if not schedules.exists():
            schedules = RentSchedule.objects.filter(
                tenant_email=request.user.email
            ).prefetch_related('payment_history')

        for schedule in schedules:
            if schedule.status != 'active':
                continue

            payments = list(schedule.payment_history.all())
            for due_date in get_candidate_due_dates(schedule.due_day, today):
                if due_date < schedule.start_date:
                    continue
                if schedule.end_date and due_date > schedule.end_date:
                    continue

                days_until_due = (due_date - today).days
                if not (-30 <= days_until_due <= 14):
                    continue

                cycle_id = (schedule.id, due_date)
                if cycle_id in seen_cycles or is_cycle_paid(payments, due_date):
                    continue

                seen_cycles.add(cycle_id)
                cycle_key = due_date.strftime('%Y-%m')
                reminders.append({
                    'id': f"rent-{schedule.id}-{cycle_key}",
                    'scheduleId': schedule.id,
                    'roomName': schedule.room_name,
                    'dueDate': due_date.isoformat(),
                    'amount': float(schedule.monthly_rent),
                    'daysUntilDue': days_until_due,
                    'isOverdue': days_until_due < 0,
                })

        return Response({'success': True, 'data': reminders})


# ─── Chat Channels & Messages API ───────────────────────────────────────────

class ChatChannelView(APIView):
    permission_classes = [IsAuthenticated]
    
    def get(self, request):
        user = request.user
        
        if is_admin(user):
            channels = ChatChannel.objects.select_related('tenant', 'admin').all().prefetch_related('messages')
            serializer = serializers.ChatChannelSerializer(channels, many=True)
            return Response({'success': True, 'data': serializer.data})
        else:
            # Tenant
            # Find active assignment to know the property name
            assignment = TenantAssignment.objects.filter(tenant=user, status='active').first()
            prop_name = assignment.property_name if assignment else "General Inquiry"
            
            # Get or create channel for this tenant
            channel, created = ChatChannel.objects.get_or_create(
                tenant=user,
                defaults={'property_name': prop_name}
            )
            # Update property name if it changed/was initialized
            if not created and assignment and channel.property_name != assignment.property_name:
                channel.property_name = assignment.property_name
                channel.save()
                
            serializer = serializers.ChatChannelSerializer(channel)
            return Response({'success': True, 'data': serializer.data})

    def post(self, request):
        user = request.user
        
        if is_admin(user):
            tenant_id = request.data.get('tenant_id')
            property_name = request.data.get('property_name')
            
            if not tenant_id or not property_name:
                return Response({'success': False, 'error': 'tenant_id and property_name are required'}, status=400)
                
            from django.contrib.auth.models import User
            try:
                tenant_user = User.objects.get(id=tenant_id)
            except User.DoesNotExist:
                return Response({'success': False, 'error': 'Tenant user not found'}, status=404)
                
            channel, created = ChatChannel.objects.get_or_create(
                tenant=tenant_user,
                defaults={'property_name': property_name, 'admin': user}
            )
            serializer = serializers.ChatChannelSerializer(channel)
            return Response({'success': True, 'data': serializer.data}, status=201 if created else 200)
        else:
            return Response({'success': False, 'error': 'Permission denied'}, status=403)



class ChatMessageView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, channel_id):
        try:
            channel = ChatChannel.objects.get(id=channel_id)
        except ChatChannel.DoesNotExist:
            return Response({'success': False, 'error': 'Channel not found'}, status=404)
        
        # Verify permissions: only admin or the channel's tenant can read
        user = request.user
        if not is_owner_or_admin(user, channel, 'tenant'):
            return Response({'success': False, 'error': 'Permission denied'}, status=403)
            
        messages = channel.messages.all().order_by('created_at')
        serializer = serializers.ChatMessageSerializer(messages, many=True)
        return Response({'success': True, 'data': serializer.data})

    def post(self, request, channel_id):
        try:
            channel = ChatChannel.objects.get(id=channel_id)
        except ChatChannel.DoesNotExist:
            return Response({'success': False, 'error': 'Channel not found'}, status=404)
            
        user = request.user
        user_is_admin = is_admin(user)
        if not is_owner_or_admin(user, channel, 'tenant'):
            return Response({'success': False, 'error': 'Permission denied'}, status=403)

        serializer = serializers.ChatMessageSerializer(data=request.data)
        if serializer.is_valid():
            msg = serializer.save(channel=channel, sender=user)
            
            # Extract text if file uploaded
            if msg.file_url:
                try:
                    from bookings_app.services.document_extractor import extract_text_from_url
                    msg.extracted_text = extract_text_from_url(msg.file_url, msg.file_name)
                    msg.save(update_fields=['extracted_text'])
                except Exception:
                    # Log but don't fail message creation
                    logger.exception("Document text extraction failed for chat message=%s", msg.pk)
                
                # Copy file to tenant documents if sent by an admin
                if user_is_admin:
                    try:
                        from rooms.models import PropertyDocument
                        PropertyDocument.objects.create(
                            property_id=channel.property_name,
                            tenant=channel.tenant,
                            uploaded_by=user,
                            name=msg.file_name or "Chat Attachment",
                            file_url=msg.file_url,
                            type='other',
                            status='approved',
                            admin_notes="Uploaded via Admin Chat"
                        )
                    except Exception:
                        logger.exception("Failed to copy chat attachment to tenant documents for message=%s", msg.pk)
                    
            return Response({'success': True, 'data': serializers.ChatMessageSerializer(msg).data}, status=201)
        return Response({'success': False, 'error': serializer.errors}, status=400)


# ─── AI Tenancy Agreement Draft Generator ─────────────────────────────────────

class GenerateAgreementView(APIView):
    permission_classes = [IsAdmin] # Only admins generate drafts

    def post(self, request):
        channel_id = request.data.get('channel_id')
        if not channel_id:
            return Response({'success': False, 'error': 'channel_id is required'}, status=400)
            
        try:
            channel = ChatChannel.objects.get(id=channel_id)
        except ChatChannel.DoesNotExist:
            return Response({'success': False, 'error': 'Channel not found'}, status=404)
            
        # Get active assignment for the tenant to gather baseline contract info
        tenant = channel.tenant
        assignment = TenantAssignment.objects.filter(tenant=tenant, status='active').first()
        
        # Build context from assignment
        tenant_identifier = f"{tenant.first_name} {tenant.last_name}".strip() or tenant.email or tenant.username
        details_context = f"Tenant: {tenant_identifier}\nTenant Email: {tenant.email}\n"
        if assignment:
            details_context += f"Property Name: {assignment.property_name}\n"
            details_context += f"Room: {assignment.room.name if assignment.room else 'N/A'}\n"
            details_context += f"Monthly Rent: £{assignment.monthly_rent}\n"
            details_context += f"Security Deposit: £{assignment.deposit}\n"
            details_context += f"Start Date: {assignment.start_date}\n"
            if assignment.end_date:
                details_context += f"End Date: {assignment.end_date}\n"
        else:
            details_context += f"Property Name: {channel.property_name}\n"
            
        # Compile Chat History
        chat_messages = channel.messages.all().order_by('created_at')
        chat_log = ""
        extracted_documents_content = ""
        
        for msg in chat_messages:
            sender_label = "Admin" if is_admin(msg.sender) else "Tenant"
            sender_identifier = f"{msg.sender.first_name} {msg.sender.last_name}".strip() or msg.sender.email or msg.sender.username
            chat_log += f"[{msg.created_at.strftime('%Y-%m-%d %H:%M')}] {sender_label} ({sender_identifier}): {msg.content}\n"
            
            if msg.file_url and msg.extracted_text:
                extracted_documents_content += f"--- Document Shared: {msg.file_name or 'unnamed'} ---\n{msg.extracted_text}\n\n"
                
        # Call Groq API
        from openai import OpenAI
        from django.conf import settings
        
        api_key = getattr(settings, 'NEOSCAPE_API_KEY', '')
        if not api_key:
            return Response({'success': False, 'error': 'Groq/NeoScape API Key is not configured on the backend settings.'}, status=500)
            
        try:
            client = OpenAI(
                api_key=api_key,
                base_url="https://api.groq.com/openai/v1"
            )
            
            SYSTEM_PROMPT = """You are a professional real estate legal assistant. 
Your job is to generate a comprehensive Tenancy Agreement in Markdown format.
Use the provided Chat History (negotiations), System Records (assignment details), and Extracted Terms/Inventory Files.
Ensure you cover:
1. Names of parties (Landlord/Tenant).
2. Property Address and Room details.
3. Rental terms (amount, due date, deposit).
4. Rules, terms and conditions.
5. Inventory list of items and their condition (based on the chat and uploaded files).
Return only the Markdown agreement ready to sign. Do not include introductory notes, chat banter, or explanation. Begin directly with the contract title (e.g. # RESIDENTIAL TENANCY AGREEMENT)."""

            USER_PROMPT = f"""System Records (Baseline Details):
{details_context}

Chat History:
{chat_log}

Extracted Document Texts (shared terms/inventories):
{extracted_documents_content}
"""

            response = client.chat.completions.create(
                model="llama-3.3-70b-versatile",
                messages=[
                    {"role": "system", "content": SYSTEM_PROMPT},
                    {"role": "user", "content": USER_PROMPT}
                ],
                temperature=0.2,
            )
            
            agreement_text = response.choices[0].message.content
            
            # Create or update draft agreement in database
            agreement, created = TenancyAgreement.objects.get_or_create(
                channel=channel,
                defaults={
                    'property_name': channel.property_name,
                    'tenant': tenant,
                    'room_id': assignment.room.id if assignment and assignment.room else None,
                    'agreement_text': agreement_text,
                    'status': 'draft'
                }
            )
            if not created:
                agreement.agreement_text = agreement_text
                # Reset signatures since we regenerated the draft
                agreement.tenant_signed = False
                agreement.tenant_signature_svg = None
                agreement.tenant_signed_at = None
                agreement.admin_signed = False
                agreement.admin_signature_svg = None
                agreement.admin_signed_at = None
                agreement.status = 'draft'
                agreement.save()
                
            return Response({
                'success': True,
                'data': serializers.TenancyAgreementSerializer(agreement).data
            })
            
        except Exception:
            logger.exception("AI agreement generation failed for channel=%s", channel_id)
            return Response(
                {'success': False, 'error': 'Failed to generate tenancy agreement. Please try again later.'},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )


# ─── Tenancy Agreement Signatures & Review API ─────────────────────────────────

VALID_AGREEMENT_STATUSES = frozenset({'draft', 'signed', 'rejected'})


class TenancyAgreementView(APIView):
    permission_classes = [IsAdminOrTenantRole, IsOwnerOrAdmin]
    owner_fields = ('tenant',)

    def get(self, request):
        channel_id = request.query_params.get('channel_id')
        user = request.user

        if channel_id:
            try:
                channel = ChatChannel.objects.get(id=channel_id)
            except (ChatChannel.DoesNotExist, ValueError, TypeError):
                return Response({'success': False, 'error': 'Channel not found'}, status=404)

            self.check_object_permissions(request, channel)
            agreements = TenancyAgreement.objects.filter(channel=channel)
        else:
            if is_admin(user):
                agreements = TenancyAgreement.objects.all()
            else:
                agreements = TenancyAgreement.objects.filter(tenant=user)

        serializer = serializers.TenancyAgreementSerializer(agreements, many=True)
        return Response({'success': True, 'data': serializer.data})


class TenancyAgreementDetailView(APIView):
    permission_classes = [IsAdminOrTenantRole, IsOwnerOrAdmin]
    owner_fields = ('tenant',)

    def _get_agreement(self, request, pk):
        try:
            agreement = TenancyAgreement.objects.get(pk=pk)
        except TenancyAgreement.DoesNotExist:
            return None
        self.check_object_permissions(request, agreement)
        return agreement

    def get(self, request, pk):
        agreement = self._get_agreement(request, pk)
        if not agreement:
            return Response({'success': False, 'error': 'Agreement not found'}, status=404)

        return Response({'success': True, 'data': serializers.TenancyAgreementSerializer(agreement).data})

    def patch(self, request, pk):
        agreement = self._get_agreement(request, pk)
        if not agreement:
            return Response({'success': False, 'error': 'Agreement not found'}, status=404)

        if is_admin(request.user):
            status_val = request.data.get('status')
            text_val = request.data.get('agreement_text')

            if status_val is not None:
                if status_val not in VALID_AGREEMENT_STATUSES:
                    return Response({'success': False, 'error': 'Invalid status'}, status=400)
                agreement.status = status_val

            if text_val is not None:
                if not isinstance(text_val, str) or not text_val.strip():
                    return Response(
                        {'success': False, 'error': 'agreement_text must be a non-empty string.'},
                        status=400,
                    )
                agreement.agreement_text = text_val

            agreement.save()
            return Response({'success': True, 'data': serializers.TenancyAgreementSerializer(agreement).data})

        # Verified owner tenant may only reject a draft agreement and cannot alter any other fields.
        extra_keys = set(request.data.keys()) - {'status'}
        if extra_keys or request.data.get('status') != 'rejected':
            return Response({'success': False, 'error': 'Permission denied'}, status=403)

        if agreement.status != 'draft':
            return Response(
                {'success': False, 'error': 'Only draft agreements can be rejected.'},
                status=400,
            )

        agreement.status = 'rejected'
        agreement.save(update_fields=['status'])
        return Response({'success': True, 'data': serializers.TenancyAgreementSerializer(agreement).data})

    def put(self, request, pk):
        agreement = self._get_agreement(request, pk)
        if not agreement:
            return Response({'success': False, 'error': 'Agreement not found'}, status=404)

        if not is_admin(request.user):
            return Response(
                {'success': False, 'error': 'Only admins can update tenancy agreements.'},
                status=403,
            )

        text_val = request.data.get('agreement_text')
        if not isinstance(text_val, str) or not text_val.strip():
            return Response(
                {'success': False, 'error': 'agreement_text must be a non-empty string.'},
                status=400,
            )

        if 'status' in request.data:
            status_val = request.data.get('status')
            if status_val not in VALID_AGREEMENT_STATUSES:
                return Response({'success': False, 'error': 'Invalid status'}, status=400)
            agreement.status = status_val

        agreement.agreement_text = text_val
        agreement.save()
        return Response({'success': True, 'data': serializers.TenancyAgreementSerializer(agreement).data})

    def delete(self, request, pk):
        agreement = self._get_agreement(request, pk)
        if not agreement:
            return Response({'success': False, 'error': 'Agreement not found'}, status=404)

        if not is_admin(request.user):
            return Response(
                {'success': False, 'error': 'Only admins can delete tenancy agreements.'},
                status=403,
            )

        agreement.delete()
        return Response({'success': True, 'message': 'Agreement deleted'})


class SignAgreementView(APIView):
    permission_classes = [IsAdminOrTenantRole, IsOwnerOrAdmin]
    owner_fields = ('tenant',)

    def post(self, request, pk):
        try:
            agreement = TenancyAgreement.objects.get(pk=pk)
        except TenancyAgreement.DoesNotExist:
            return Response({'success': False, 'error': 'Agreement not found'}, status=404)

        self.check_object_permissions(request, agreement)

        if agreement.status == 'rejected':
            return Response(
                {'success': False, 'error': 'Cannot sign a rejected agreement.'},
                status=400,
            )

        serializer = serializers.SignAgreementSerializer(data=request.data)
        if not serializer.is_valid():
            return Response({'success': False, 'error': serializer.errors}, status=400)

        user = request.user
        signature_svg = serializer.validated_data['signature_svg']

        if is_admin(user):
            agreement.admin_signed = True
            agreement.admin_signature_svg = signature_svg
            agreement.admin_signed_at = timezone.now()
        elif is_owner(user, agreement, 'tenant'):
            agreement.tenant_signed = True
            agreement.tenant_signature_svg = signature_svg
            agreement.tenant_signed_at = timezone.now()
        else:
            return Response({'success': False, 'error': 'You are not authorized to sign this agreement.'}, status=403)

        if agreement.tenant_signed and agreement.admin_signed:
            agreement.status = 'signed'

        agreement.save()
        return Response({
            'success': True,
            'data': serializers.TenancyAgreementSerializer(agreement).data
        })


import secrets
import threading
from django.core.mail import send_mail
from django.conf import settings
from .models import ReferencingApplication

class ReferencingApplicationListCreateView(APIView):
    """
    Admin/Landlord views for managing Tenant Referencing invites and submissions.
    """
    permission_classes = [IsAdminUserRole]

    def get(self, request):
        applications = ReferencingApplication.objects.filter(is_archived_or_deleted=False).order_by('-created_at')
        serializer = serializers.ReferencingApplicationSerializer(applications, many=True)
        return Response({'success': True, 'data': serializer.data})

    def post(self, request):
        property_room_id = request.data.get('room_id')
        applicant_name = request.data.get('applicant_name')
        applicant_email = request.data.get('applicant_email')
        applicant_phone = request.data.get('applicant_phone', '')

        if not all([property_room_id, applicant_name, applicant_email]):
            return Response({'success': False, 'error': 'room_id, applicant_name, and applicant_email are required'}, status=400)

        try:
            room = Room.objects.get(pk=property_room_id)
        except Room.DoesNotExist:
            return Response({'success': False, 'error': 'Room not found'}, status=404)

        token = secrets.token_urlsafe(32)
        app = ReferencingApplication.objects.create(
            token=token,
            property_room=room,
            landlord_user=request.user,
            applicant_name=applicant_name,
            applicant_email=applicant_email,
            applicant_phone=applicant_phone,
            status='invited'
        )

        # Send invite email in background thread so API responds immediately
        frontend_base = getattr(settings, 'FRONTEND_URL', 'https://neoscapeproperties.co.uk').rstrip('/')
        invite_link = f"{frontend_base}/referencing/{token}"
        subject = f"Tenant Referencing Invitation for {room.name}"
        body = (
            f"Dear {applicant_name},\n\n"
            f"You have been invited by {request.user.username} to undergo tenant referencing for the property: {room.name} ({room.location}).\n\n"
            f"Please complete your referencing application at the following link:\n"
            f"{invite_link}\n\n"
            f"Thank you,\nNeoScape Properties Management"
        )
        from_email = getattr(settings, 'DEFAULT_FROM_EMAIL', None) or 'noreply@neoscapeproperties.com'

        def _send_email():
            try:
                send_mail(subject, body, from_email, [applicant_email], fail_silently=False)
            except Exception:
                logger.exception("Failed to send referencing invite email for application=%s", app.pk)

        threading.Thread(target=_send_email, daemon=True).start()

        return Response({
            'success': True,
            'data': serializers.ReferencingApplicationSerializer(app).data
        })


class ReferencingApplicationDetailView(APIView):
    permission_classes = [IsAdminUserRole]

    def get(self, request, pk):
        try:
            app = ReferencingApplication.objects.get(pk=pk, is_archived_or_deleted=False)
        except ReferencingApplication.DoesNotExist:
            return Response({'success': False, 'error': 'Application not found'}, status=404)
        return Response({'success': True, 'data': serializers.ReferencingApplicationSerializer(app).data})

    def patch(self, request, pk):
        try:
            app = ReferencingApplication.objects.get(pk=pk, is_archived_or_deleted=False)
        except ReferencingApplication.DoesNotExist:
            return Response({'success': False, 'error': 'Application not found'}, status=404)

        decision = request.data.get('decision')
        landlord_notes = request.data.get('landlord_override_notes')
        status_val = request.data.get('status')

        if decision:
            if decision not in dict(ReferencingApplication.DECISION_CHOICES):
                return Response({'success': False, 'error': 'Invalid decision value'}, status=400)
            app.decision = decision
            if decision == 'approve':
                app.status = 'completed'
                # Transition / Auto-transition to standard Tenant:
                # 1. Create/Get standard user with applicant_email
                from django.contrib.auth.models import User
                from .models import TenantAssignment
                
                user = User.objects.filter(email=app.applicant_email).first()
                if not user:
                    username = app.applicant_email.split('@')[0] + secrets.token_hex(3)
                    # Ensure username is unique
                    while User.objects.filter(username=username).exists():
                        username = app.applicant_email.split('@')[0] + secrets.token_hex(3)
                    
                    user = User.objects.create(
                        email=app.applicant_email,
                        username=username,
                        first_name=app.applicant_name.split(' ')[0],
                        last_name=' '.join(app.applicant_name.split(' ')[1:]) if ' ' in app.applicant_name else ''
                    )
                    user.set_unusable_password()
                    user.save()
                
                # Check if TenantAssignment already exists
                assignment_exists = TenantAssignment.objects.filter(
                    tenant=user,
                    room=app.property_room,
                    status='active'
                ).exists()
                
                if not assignment_exists:
                    from decimal import Decimal
                    TenantAssignment.objects.create(
                        tenant=user,
                        room=app.property_room,
                        property_name=app.property_room.location,
                        start_date=timezone.now().date(),
                        monthly_rent=app.property_room.price,
                        deposit=app.property_room.price * Decimal('1.5'),
                        status='pending',
                        notes=f"Created automatically from approved referencing application #{app.id}."
                    )
            elif decision == 'decline':
                app.status = 'failed'
            app.resolved_at = timezone.now()

        if landlord_notes is not None:
            app.landlord_override_notes = landlord_notes

        if status_val:
            if status_val not in dict(ReferencingApplication.STATUS_CHOICES):
                return Response({'success': False, 'error': 'Invalid status value'}, status=400)
            app.status = status_val

        app.save()
        return Response({'success': True, 'data': serializers.ReferencingApplicationSerializer(app).data})


class PublicReferencingDetailView(APIView):
    permission_classes = [] # Public view
    throttle_scope = 'public_referencing'

    def get(self, request, token):
        try:
            app = ReferencingApplication.objects.get(token=token, is_archived_or_deleted=False)
        except ReferencingApplication.DoesNotExist:
            return Response({'success': False, 'error': 'Invalid referencing token'}, status=404)
        return Response({'success': True, 'data': serializers.PublicReferencingApplicationSerializer(app).data})

    def post(self, request, token):
        try:
            app = ReferencingApplication.objects.get(token=token, is_archived_or_deleted=False)
        except ReferencingApplication.DoesNotExist:
            return Response({'success': False, 'error': 'Invalid referencing token'}, status=404)

        if app.status != 'invited':
            return Response(
                {'success': False, 'error': 'This referencing application has already been submitted.'},
                status=400,
            )

        # Save tenant submission data
        application_data = request.data.get('application_data', {})
        uploaded_documents = request.data.get('uploaded_documents', [])
        if not isinstance(application_data, dict):
            return Response({'success': False, 'error': 'application_data must be a JSON object'}, status=400)
        if not isinstance(uploaded_documents, list):
            return Response({'success': False, 'error': 'uploaded_documents must be a list'}, status=400)

        app.application_data = application_data
        app.uploaded_documents = uploaded_documents
        app.status = 'submitted'
        app.save()

        # Trigger AI Background checks immediately (or simulate/schedule)
        from .services.document_extractor import process_referencing_checks
        try:
            process_referencing_checks(app)
        except Exception:
            # Let the status still be submitted, but log the check error
            logger.exception("Automated referencing checks failed for application=%s", app.pk)
            app.landlord_override_notes = "Automated checks encountered an error and require manual review."
            app.save()

        return Response({'success': True, 'data': serializers.PublicReferencingApplicationSerializer(app).data})


class ReferencingDocumentUploadView(APIView):
    permission_classes = [] # Allow public application upload
    throttle_scope = 'public_referencing'

    def post(self, request):
        uploaded_file = request.FILES.get('file')
        if not uploaded_file:
            return Response({'success': False, 'error': 'No file uploaded'}, status=status.HTTP_400_BAD_REQUEST)

        from core.storage_backends import (
            supabase_storage,
            FileValidationError,
            StorageServiceError,
        )

        try:
            _, file_path = supabase_storage.upload_document_with_path(
                uploaded_file,
                bucket_name='documents',
                folder='referencing',
                max_size=10 * 1024 * 1024,
                allowed_extensions={'.pdf', '.jpg', '.jpeg', '.png', '.webp'},
            )
            signed_url = supabase_storage.create_signed_url(file_path, bucket_name='documents', expires_in=3600)
            return Response({
                'success': True,
                'file_url': signed_url,
                'file_path': file_path,
                'file_name': uploaded_file.name,
            })
        except FileValidationError as exc:
            return Response({'success': False, 'error': str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        except (StorageServiceError, Exception):
            logger.exception("Referencing document upload failed")
            return Response(
                {
                    'success': False,
                    'error': 'File storage service is temporarily unavailable. Please try again later.',
                },
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )


class GenerateReferencingReportView(APIView):
    """Landlord-only: Generate a PDF referencing report for a given application."""
    permission_classes = [IsAdminUserRole]
    throttle_classes = [UserRateThrottle]

    def post(self, request, pk):
        try:
            app = ReferencingApplication.objects.select_related('property_room').get(pk=pk, is_archived_or_deleted=False)
        except ReferencingApplication.DoesNotExist:
            return Response({'success': False, 'error': 'Application not found'}, status=404)

        if app.status == 'invited':
            return Response({'success': False, 'error': 'Cannot generate report before applicant has submitted.'}, status=400)

        from .services.report_generator import generate_referencing_report_pdf
        try:
            report_url = generate_referencing_report_pdf(app)
            # Refresh from DB to get the stored file_path
            app.refresh_from_db()
            return Response({
                'success': True,
                'report_pdf_url': report_url,
                'report_file_path': app.report_pdf_url,
                'data': serializers.ReferencingApplicationSerializer(app).data
            })
        except Exception:
            logger.exception("Referencing report generation failed for application=%s", pk)
            return Response(
                {'success': False, 'error': 'Failed to generate referencing report. Please try again later.'},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )


class DownloadReferencingReportView(APIView):
    """
    Landlord-only: Download the PDF referencing report for a given application.
    Generates a fresh signed URL for Supabase-stored files, or serves local files
    with proper Content-Disposition headers.
    """
    permission_classes = [IsAdminUserRole]

    def get(self, request, pk):
        try:
            app = ReferencingApplication.objects.select_related('property_room').get(pk=pk, is_archived_or_deleted=False)
        except ReferencingApplication.DoesNotExist:
            return Response({'success': False, 'error': 'Application not found'}, status=404)

        if not app.report_pdf_url:
            return Response({'success': False, 'error': 'No report has been generated yet.'}, status=404)

        stored_path = app.report_pdf_url

        # Case 1: Supabase file path (e.g. "referencing_reports/xxx.pdf")
        if stored_path.startswith('referencing_reports/'):
            from core.storage_backends import supabase_storage
            signed_url = supabase_storage.create_signed_url(
                stored_path, bucket_name='documents', expires_in=3600
            )
            if signed_url:
                return Response({
                    'success': True,
                    'download_url': signed_url,
                    'file_name': f'referencing_report_{app.id}.pdf',
                    'content_type': 'application/pdf',
                })
            else:
                return Response({
                    'success': False,
                    'error': 'Failed to generate download URL. The file may no longer exist in storage.'
                }, status=500)

        # Case 2: Local file path (e.g. "/media/referencing_reports/xxx.pdf")
        import os
        from django.conf import settings as django_settings
        from django.http import FileResponse

        if stored_path.startswith(django_settings.MEDIA_URL):
            # Strip the MEDIA_URL prefix to get relative path
            relative_path = stored_path[len(django_settings.MEDIA_URL):]
            absolute_path = os.path.join(django_settings.MEDIA_ROOT, relative_path)
        else:
            absolute_path = os.path.join(django_settings.MEDIA_ROOT, stored_path)

        if os.path.exists(absolute_path):
            response = FileResponse(
                open(absolute_path, 'rb'),
                content_type='application/pdf',
            )
            response['Content-Disposition'] = f'attachment; filename="referencing_report_{app.id}.pdf"'
            return response

        # Case 3: Legacy signed URL (still valid or expired)
        if stored_path.startswith('http'):
            return Response({
                'success': True,
                'download_url': stored_path,
                'file_name': f'referencing_report_{app.id}.pdf',
                'content_type': 'application/pdf',
                'warning': 'This is a legacy URL that may have expired. Consider regenerating the report.'
            })

        return Response({
            'success': False,
            'error': 'Report file could not be located. Please regenerate the report.'
        }, status=404)


# ── Stripe Payment Views ──────────────────────────────────────────────

def _can_access_rent_payment(user, payment) -> bool:
    """Return True if user is a verified admin or owns the payment's rent schedule."""
    if is_admin(user):
        return True
    schedule = payment.schedule
    if is_owner(user, schedule, owner_fields=('tenant_user',)):
        return True
    if schedule.assignment_id and is_owner(user, schedule.assignment, owner_fields=('tenant',)):
        return True
    # Same fallback MyRentSchedulesView uses: a schedule with no linked user
    # is matched to the tenant by email, so that tenant must be able to pay it.
    schedule_email = (schedule.tenant_email or '').strip().lower()
    user_email = (getattr(user, 'email', '') or '').strip().lower()
    if schedule.tenant_user_id is None and schedule_email and schedule_email == user_email:
        return True
    return False


def _build_stripe_redirect_urls() -> tuple[str, str]:
    """Build trusted Stripe Checkout redirect URLs from server FRONTEND_URL setting."""
    frontend_base = (getattr(settings, 'FRONTEND_URL', '') or 'https://neoscapeproperties.co.uk').strip().rstrip('/')
    success_url = f"{frontend_base}/tenant/rent?payment=success&session_id={{CHECKOUT_SESSION_ID}}"
    cancel_url = f"{frontend_base}/tenant/rent?payment=cancelled"
    return success_url, cancel_url


class StripeCheckoutSessionView(APIView):
    """
    Create a Stripe Checkout Session for a pending RentPayment.
    POST body: { "payment_id": 123 }
    """
    permission_classes = [IsAuthenticated]

    def post(self, request):
        from .models import RentPayment
        from .services.stripe_services import create_checkout_session

        payment_id = request.data.get('payment_id')
        if not payment_id:
            return Response({'success': False, 'error': 'payment_id is required'}, status=400)

        try:
            payment = RentPayment.objects.select_related('schedule', 'schedule__assignment').get(pk=payment_id)
        except (RentPayment.DoesNotExist, ValueError, TypeError):
            return Response({'success': False, 'error': 'Payment not found'}, status=404)

        if not _can_access_rent_payment(request.user, payment):
            return Response({'success': False, 'error': 'You do not have permission to access this payment.'}, status=403)

        if payment.status == 'paid':
            return Response({'success': False, 'error': 'Payment is already paid'}, status=400)

        success_url, cancel_url = _build_stripe_redirect_urls()

        try:
            session = create_checkout_session(payment, success_url, cancel_url)
            return Response({
                'success': True,
                'checkout_url': session.url,
                'session_id': session.id,
            })
        except Exception:
            logger.exception("Stripe checkout session creation failed for payment=%s", payment.pk)
            return Response(
                {'success': False, 'error': 'Unable to initiate payment session. Please try again later.'},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )


class StripeWebhookView(APIView):
    """
    Stripe webhook endpoint to handle payment events.
    STRIPE_WEBHOOK_SECRET is strictly required; unverified payloads are always rejected.
    """
    permission_classes = []  # No auth — Stripe calls this
    authentication_classes = []

    def post(self, request):
        import stripe
        from .models import RentPayment

        webhook_secret = (getattr(settings, 'STRIPE_WEBHOOK_SECRET', '') or '').strip()
        if not webhook_secret:
            logger.critical("[StripeWebhookView] STRIPE_WEBHOOK_SECRET is missing or empty; refusing to process webhook.")
            return Response({'error': 'Webhook secret is not configured.'}, status=500)

        payload = request.body
        sig_header = request.META.get('HTTP_STRIPE_SIGNATURE', '')
        if not sig_header:
            return Response({'error': 'Missing Stripe-Signature header'}, status=400)

        try:
            event = stripe.Webhook.construct_event(payload, sig_header, webhook_secret)
        except ValueError:
            return Response({'error': 'Invalid payload'}, status=400)
        except stripe.error.SignatureVerificationError:
            return Response({'error': 'Invalid signature'}, status=400)

        # Handle checkout.session.completed
        if event and event.type == 'checkout.session.completed':
            session = event.data.object
            payment_id = getattr(session, 'client_reference_id', None) or (getattr(session, 'metadata', {}) or {}).get('payment_id')

            if payment_id:
                try:
                    payment = RentPayment.objects.get(pk=int(payment_id))
                    payment.status = 'paid'
                    payment.paid_amount = payment.amount
                    payment.paid_date = timezone.localdate()
                    payment.payment_method = 'stripe'
                    payment.stripe_payment_intent_id = str(getattr(session, 'payment_intent', '') or '')
                    payment.save(update_fields=[
                        'status', 'paid_amount', 'paid_date',
                        'payment_method', 'stripe_payment_intent_id'
                    ])
                except (RentPayment.DoesNotExist, ValueError, TypeError):
                    logger.warning(
                        "[StripeWebhookView] Could not match payment_id=%r to a RentPayment record",
                        payment_id,
                    )

        return Response({'status': 'ok'})


class StripePaymentSuccessView(APIView):
    """
    Called by the frontend after returning from Stripe Checkout.
    Verifies the session and marks payment as paid if not already handled by webhook.
    GET ?session_id=cs_xxx
    """
    permission_classes = [IsAuthenticated]

    def get(self, request):
        import stripe
        from .models import RentPayment

        stripe_key = (getattr(settings, 'STRIPE_SECRET_KEY', '') or '').strip()
        if not stripe_key:
            logger.error("[StripePaymentSuccessView] STRIPE_SECRET_KEY is missing from settings.")
            return Response({'success': False, 'error': 'Stripe secret key is missing from backend configuration.'}, status=500)

        stripe.api_key = stripe_key
        session_id = request.query_params.get('session_id')

        if not session_id:
            return Response({'success': False, 'error': 'session_id is required'}, status=400)

        try:
            session = stripe.checkout.Session.retrieve(session_id)
        except stripe.error.InvalidRequestError:
            logger.warning("[StripePaymentSuccessView] Invalid Stripe session_id=%r", session_id, exc_info=True)
            return Response({'success': False, 'error': 'Invalid payment session.'}, status=400)
        except Exception:
            logger.exception("[StripePaymentSuccessView] Stripe session.retrieve failed for session_id=%r", session_id)
            return Response(
                {'success': False, 'error': 'Unable to verify payment session. Please try again later.'},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )

        if session.payment_status != 'paid':
            logger.warning(f"[StripePaymentSuccessView] Session {session_id} payment status is '{session.payment_status}' instead of 'paid'")
            return Response({'success': False, 'error': f'Payment status is {session.payment_status}', 'payment_status': session.payment_status}, status=402)

        payment_id = session.client_reference_id or (session.metadata or {}).get('payment_id')
        if not payment_id:
            logger.error(f"[StripePaymentSuccessView] Session {session_id} has no client_reference_id or payment_id in metadata")
            return Response({'success': False, 'error': 'Could not identify payment record from session'}, status=400)

        try:
            payment = RentPayment.objects.select_related('schedule', 'schedule__assignment').get(pk=int(payment_id))
        except (ValueError, TypeError):
            logger.error(f"[StripePaymentSuccessView] Invalid payment_id {payment_id!r} in session {session_id}")
            return Response({'success': False, 'error': 'Invalid payment identifier in session'}, status=400)
        except RentPayment.DoesNotExist:
            logger.error(f"[StripePaymentSuccessView] RentPayment #{payment_id} not found")
            return Response({'success': False, 'error': f'Payment #{payment_id} record not found'}, status=404)

        if not _can_access_rent_payment(request.user, payment):
            logger.warning(f"[StripePaymentSuccessView] Forbidden access by user={request.user.pk} to RentPayment #{payment.id}")
            return Response({'success': False, 'error': 'You do not have permission to access this payment.'}, status=403)

        if payment.status != 'paid':
            payment.status = 'paid'
            payment.paid_amount = payment.amount
            payment.paid_date = timezone.localdate()
            payment.payment_method = 'stripe'
            payment.stripe_payment_intent_id = getattr(session, 'payment_intent', '') or ''
            payment.save(update_fields=[
                'status', 'paid_amount', 'paid_date',
                'payment_method', 'stripe_payment_intent_id'
            ])
            logger.info(f"[StripePaymentSuccessView] Marked RentPayment #{payment.id} as PAID via Stripe session {session_id}")

        return Response({
            'success': True,
            'message': 'Payment confirmed',
            'payment_id': payment.id,
            'status': payment.status,
        })
