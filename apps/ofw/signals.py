"""Housekeeping for records removed through the management or portal UI.

Django cascades database rows, but it does not remove files from storage or
clean up notifications that point at a record that no longer exists.  These
handlers keep the media directory and notification centre consistent with the
database.

Also tracks OFW account activity so management and agency staff can see which
OFWs have been inactive for 3-5 days and need a welfare check / police escalation.

Every handler is wrapped in ``try/except`` so a housekeeping failure never
turns a user's save / login / delete into a 500 error.
"""

import logging

from django.contrib.auth.models import User
from django.contrib.auth.signals import user_logged_in
from django.db.models.signals import post_delete, post_save, pre_save
from django.dispatch import receiver
from django.urls import NoReverseMatch, reverse
from django.utils import timezone

from .models import (
    CheckIn,
    Concern,
    ConcernProof,
    EmergencyAlert,
    LocationTracker,
    MonitoringReport,
    Notification,
    OFWActivity,
    OFWProfile,
    PoliceReport,
    SafeLocation,
    WelfareAssessment,
)

logger = logging.getLogger(__name__)


def _file_name(field_file):
    return getattr(field_file, 'name', '') or ''


def _delete_stored_name(storage, name):
    if not name or storage is None:
        return
    try:
        storage.delete(name)
    except Exception:
        # A missing file (or a storage backend that cannot delete) must not
        # turn a successful record deletion into a 500 response.
        pass


def _delete_stored_file(field_file):
    try:
        _delete_stored_name(getattr(field_file, 'storage', None), _file_name(field_file))
    except Exception:
        pass


def _delete_notifications_for(url):
    if not url:
        return
    try:
        Notification.objects.filter(url=url).delete()
    except Exception:
        pass


def _safe_reverse(view_name, *args):
    try:
        return reverse(view_name, args=args)
    except (NoReverseMatch, Exception):
        return ''


@receiver(post_delete, sender=ConcernProof)
def delete_concern_proof_file(sender, instance, **kwargs):
    try:
        _delete_stored_file(instance.file)
    except Exception:
        logger.exception('delete_concern_proof_file failed for ConcernProof %s', instance.pk)


@receiver(post_delete, sender=Concern)
def delete_concern_notifications(sender, instance, **kwargs):
    try:
        _delete_notifications_for(
            _safe_reverse('ofw:concern_detail', instance.pk)
        )
    except Exception:
        logger.exception('delete_concern_notifications failed for Concern %s', instance.pk)


@receiver(post_delete, sender=CheckIn)
def delete_checkin_notifications(sender, instance, **kwargs):
    try:
        _delete_notifications_for(
            _safe_reverse('ofw:checkin_detail', instance.pk)
        )
    except Exception:
        logger.exception('delete_checkin_notifications failed for CheckIn %s', instance.pk)


@receiver(post_delete, sender=OFWProfile)
def delete_profile_file_and_notifications(sender, instance, **kwargs):
    try:
        _delete_stored_file(instance.profile_picture)
        _delete_notifications_for(
            _safe_reverse('ofw:profile_detail', instance.pk)
        )
    except Exception:
        logger.exception('delete_profile_file_and_notifications failed for OFWProfile %s', instance.pk)


@receiver(post_delete, sender=MonitoringReport)
def delete_report_attachment(sender, instance, **kwargs):
    try:
        _delete_stored_file(instance.attachment)
    except Exception:
        logger.exception('delete_report_attachment failed for MonitoringReport %s', instance.pk)


@receiver(pre_save, sender=OFWProfile)
def remember_replaced_profile_picture(sender, instance, **kwargs):
    try:
        if not instance.pk:
            return
        previous = sender.objects.get(pk=instance.pk)
        instance._replaced_profile_picture_name = _file_name(previous.profile_picture)
    except sender.DoesNotExist:
        return
    except Exception:
        logger.exception('remember_replaced_profile_picture failed for OFWProfile %s', instance.pk)


@receiver(pre_save, sender=OFWProfile)
def stamp_welfare_status_change(sender, instance, **kwargs):
    """Record when a staff member changes the welfare status by hand."""
    try:
        if not instance.pk:
            return
        previous = sender.objects.only('welfare_status').get(pk=instance.pk)
        if previous.welfare_status != instance.welfare_status:
            instance.welfare_status_updated_at = timezone.now()
    except sender.DoesNotExist:
        return
    except Exception:
        logger.exception('stamp_welfare_status_change failed for OFWProfile %s', instance.pk)


@receiver(post_save, sender=OFWProfile)
def delete_replaced_profile_picture(sender, instance, **kwargs):
    try:
        old_name = getattr(instance, '_replaced_profile_picture_name', '')
        new_name = _file_name(instance.profile_picture)
        if old_name and old_name != new_name:
            _delete_stored_name(instance.profile_picture.storage, old_name)
        if hasattr(instance, '_replaced_profile_picture_name'):
            del instance._replaced_profile_picture_name
    except Exception:
        logger.exception('delete_replaced_profile_picture failed for OFWProfile %s', instance.pk)


@receiver(pre_save, sender=MonitoringReport)
def remember_replaced_report_attachment(sender, instance, **kwargs):
    try:
        if not instance.pk:
            return
        previous = sender.objects.get(pk=instance.pk)
        instance._replaced_report_attachment_name = _file_name(previous.attachment)
    except sender.DoesNotExist:
        return
    except Exception:
        logger.exception('remember_replaced_report_attachment failed for MonitoringReport %s', instance.pk)


@receiver(post_save, sender=MonitoringReport)
def delete_replaced_report_attachment(sender, instance, **kwargs):
    try:
        old_name = getattr(instance, '_replaced_report_attachment_name', '')
        new_name = _file_name(instance.attachment)
        if old_name and old_name != new_name:
            _delete_stored_name(instance.attachment.storage, old_name)
        if hasattr(instance, '_replaced_report_attachment_name'):
            del instance._replaced_report_attachment_name
    except Exception:
        logger.exception('delete_replaced_report_attachment failed for MonitoringReport %s', instance.pk)


# ---------------------------------------------------------------------------
# OFW activity tracking (inactive account detection + emergency alerts)
# ---------------------------------------------------------------------------


@receiver(post_save, sender=User)
def ensure_ofw_activity(sender, instance, created, **kwargs):
    """Create an OFWActivity row for every new OFW (non-staff) user."""
    try:
        if created and not instance.is_staff and not instance.is_superuser:
            OFWActivity.objects.get_or_create(user=instance)
    except Exception:
        logger.exception('ensure_ofw_activity failed for user %s', instance.pk)


@receiver(post_save, sender=OFWProfile)
def update_activity_on_profile_change(sender, instance, created=False, **kwargs):
    """Record profile edits without treating them as a successful login.

    A brand-new profile is not activity: the row is created with an empty
    activity clock so a freshly imported OFW still gets a fair 3-day window.
    """
    try:
        if created or not instance.user_id:
            return
        activity, _ = OFWActivity.objects.get_or_create(user_id=instance.user_id)
        activity.last_activity_at = timezone.now()
        activity.save(update_fields=['last_activity_at', 'updated_at'])
    except Exception:
        logger.exception('update_activity_on_profile_change failed for OFWProfile %s', instance.pk)


@receiver(user_logged_in)
def update_activity_on_login(sender, request, user, **kwargs):
    """Bump last_login_at / last_activity_at when an OFW signs in."""
    try:
        if not user.is_staff and not user.is_superuser:
            activity, _ = OFWActivity.objects.get_or_create(user=user)
            now = timezone.now()
            activity.last_login_at = now
            activity.last_activity_at = now
            activity.is_account_active = True
            activity.days_inactive = 0
            activity.warning_sent_at = None
            activity.followup_sent_at = None
            activity.escalated_to_police_at = None
            activity.save(update_fields=[
                'last_login_at', 'last_activity_at',
                'is_account_active', 'days_inactive', 'updated_at',
                'warning_sent_at', 'followup_sent_at', 'escalated_to_police_at',
            ])
            # A successful login clears the "Unreachable" contact flag only.  It
            # never lowers an In Danger or Needs Assistance status.
            from .welfare import clear_unreachable_on_login
            clear_unreachable_on_login(user)
    except Exception:
        logger.exception('update_activity_on_login failed for user %s', user.pk)


# ---------------------------------------------------------------------------
# Automatic welfare status updates
# ---------------------------------------------------------------------------


@receiver(post_save, sender=WelfareAssessment)
def sync_welfare_status_from_assessment(sender, instance, **kwargs):
    try:
        from .welfare import sync_from_assessment
        sync_from_assessment(instance)
    except Exception:
        logger.exception('sync_welfare_status_from_assessment failed for WelfareAssessment %s', instance.pk)


@receiver(post_save, sender=CheckIn)
def sync_welfare_status_from_checkin(sender, instance, **kwargs):
    try:
        from .welfare import sync_from_checkin
        sync_from_checkin(instance)
        # A check-in is the strongest sign that the OFW is reachable, so it also
        # resets the portal activity clock used by the login-warning page.
        if instance.user_id and not getattr(instance.user, 'is_staff', False):
            OFWActivity.objects.filter(user_id=instance.user_id).update(
                last_activity_at=instance.checkin_date or timezone.now(),
                updated_at=timezone.now(),
            )
    except Exception:
        logger.exception('sync_welfare_status_from_checkin failed for CheckIn %s', instance.pk)
