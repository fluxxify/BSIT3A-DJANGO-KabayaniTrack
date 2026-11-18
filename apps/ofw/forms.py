"""ModelForms for the OFW monitoring domain with Bootstrap-friendly widgets."""

import os
import re

from django import forms
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.core.validators import RegexValidator
from django.db.models import Q
from django.utils import timezone

from apps.core.validators import validate_phone_number
from apps.users.agencies import (
    agency_for_user,
    has_agency_assignment,
    is_global_staff,
)
from apps.users.models import Agency

from .locations import COUNTRY_CHOICES, canonical_country
from .models import (
    CheckIn,
    Concern,
    ConcernProof,
    EmergencyContact,
    MonitoringReport,
    OFWProfile,
    SafeLocationSuggestion,
    WelfareAssessment,
)


class MultipleFileInput(forms.ClearableFileInput):
    allow_multiple_selected = True


class MultipleFileField(forms.FileField):
    """A FileField that accepts several files at once (Django docs pattern)."""

    def __init__(self, *args, **kwargs):
        kwargs.setdefault('widget', MultipleFileInput())
        super().__init__(*args, **kwargs)

    def clean(self, data, initial=None):
        single_file_clean = super().clean
        if not data:
            return []
        if not isinstance(data, (list, tuple)):
            raise ValidationError('Invalid file upload.', code='invalid')
        return [single_file_clean(item, initial) for item in data]


class StyledModelForm(forms.ModelForm):
    """Base ModelForm that applies Tabler/Bootstrap styling and scopes OFW choices."""

    def __init__(self, *args, user=None, **kwargs):
        self.user = user
        super().__init__(*args, **kwargs)

        agency = agency_for_user(user) if user is not None else None

        if user is not None and 'ofw' in self.fields:
            if is_global_staff(user):
                self.fields['ofw'].queryset = OFWProfile.objects.all()
            elif agency is not None:
                self.fields['ofw'].queryset = OFWProfile.objects.filter(
                    agency_org=agency,
                )
            elif has_agency_assignment(user):
                self.fields['ofw'].queryset = OFWProfile.objects.none()
            else:
                self.fields['ofw'].queryset = OFWProfile.objects.filter(user=user)

        if user is not None and 'concern' in self.fields:
            if is_global_staff(user):
                self.fields['concern'].queryset = Concern.objects.all()
            elif agency is not None:
                self.fields['concern'].queryset = Concern.objects.filter(
                    ofw__agency_org=agency,
                )
            elif has_agency_assignment(user):
                self.fields['concern'].queryset = Concern.objects.none()
            else:
                self.fields['concern'].queryset = Concern.objects.filter(user=user)

        if user is not None and 'agency_org' in self.fields:
            if agency is not None:
                self.fields['agency_org'].queryset = Agency.objects.filter(
                    pk=agency.pk,
                )
                self.fields['agency_org'].initial = agency
            elif has_agency_assignment(user):
                self.fields['agency_org'].queryset = Agency.objects.none()
            else:
                self.fields['agency_org'].queryset = Agency.objects.filter(
                    is_active=True,
                )

        for field in self.fields.values():
            widget = field.widget
            if isinstance(widget, forms.CheckboxInput):
                widget.attrs.setdefault('class', 'form-check-input')
            elif isinstance(widget, forms.Select):
                widget.attrs.setdefault('class', 'form-select')
            elif isinstance(widget, forms.FileInput):
                widget.attrs.setdefault('class', 'form-control')
            else:
                widget.attrs.setdefault('class', 'form-control')

            if isinstance(widget, forms.DateTimeInput) and not isinstance(widget, forms.DateInput):
                widget.input_type = 'datetime-local'
            elif isinstance(widget, forms.DateInput):
                widget.input_type = 'date'


class PassportNumberMixin:
    """Validate the passport number and store a blank one as NULL.

    ``passport_number`` is unique, so keeping blank values as ``''`` would make
    every profile without a passport collide with the first one.  ``None`` is
    ignored by Django's unique validation and stored as NULL in the database.
    """

    def clean_passport_number(self):
        value = (self.cleaned_data.get('passport_number') or '').strip()
        if not value:
            return None
        if len(value) > 20:
            raise ValidationError('Passport number must be 20 characters or less.')
        if not re.fullmatch(r'[A-Za-z0-9]+', value):
            raise ValidationError('Passport number must contain letters and numbers only.')
        return value


class PhoneNumberMixin:
    """Apply the shared phone rule to ``contact_number`` and ``phone`` fields."""

    phone_max_length = 20
    phone_allow_lists = False

    def clean_contact_number(self):
        return validate_phone_number(
            self.cleaned_data.get('contact_number'),
            max_length=self.phone_max_length,
            allow_lists=self.phone_allow_lists,
        )

    def clean_phone(self):
        return validate_phone_number(
            self.cleaned_data.get('phone'),
            max_length=self.phone_max_length,
            allow_lists=self.phone_allow_lists,
        )


class OFWProfileForm(PassportNumberMixin, PhoneNumberMixin, StyledModelForm):
    user = forms.ModelChoiceField(
        queryset=get_user_model().objects.none(),
        required=False,
        label='Portal account',
        help_text=(
            'Link this profile to an OFW login account. Leave blank for a '
            'staff-created profile that has no portal account yet.'
        ),
    )

    class Meta:
        model = OFWProfile
        fields = [
            'user',
            'first_name', 'middle_name', 'last_name', 'suffix', 'passport_number', 'birth_date', 'age', 'sex',
            'contact_number', 'email', 'permanent_address', 'country',
            'city_abroad', 'employer_name', 'occupation', 'agency_org',
            'deployment_date', 'contract_end_date', 'welfare_status', 'remarks',
        ]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if (
            self.user is not None
            and not (self.user.is_superuser or self.user.is_staff)
        ):
            # An OFW may maintain their own identity/contact fields through the
            # generic endpoint, but case-management fields stay staff-only.
            for name in ('user', 'agency_org', 'welfare_status', 'remarks'):
                self.fields.pop(name, None)
        elif 'user' in self.fields:
            # Only real OFW login accounts can own a profile.  Active OFW
            # accounts are offered for new links, and any account that already
            # owns a profile stays in the list so the shared edit modal can
            # show the account a record is linked to; clean_user() stops an
            # account from being linked to a second profile.
            accounts = get_user_model().objects.filter(
                Q(is_active=True, is_staff=False, is_superuser=False)
                | Q(ofw_profiles__isnull=False)
            ).distinct()
            self.fields['user'].queryset = accounts.order_by(
                'first_name', 'last_name', 'username',
            )
        if 'welfare_status' in self.fields:
            self.fields['welfare_status'].help_text = (
                'Current welfare condition. Stable: no action needed. '
                'Needs Assistance: follow up within 3 days. '
                'In Danger: act immediately. Repatriated: no longer abroad. '
                'Unreachable: no contact yet, please verify.'
            )

    def clean_user(self):
        account = self.cleaned_data.get('user')
        if account is None:
            return account
        if self.instance.pk and self.instance.user_id == account.pk:
            # Keep an existing link untouched, even for legacy records that
            # share an account, so an unrelated profile edit is never blocked.
            return account
        linked = OFWProfile.objects.filter(user=account)
        if self.instance.pk:
            linked = linked.exclude(pk=self.instance.pk)
        if linked.exists():
            raise ValidationError(
                'That portal account already has an OFW profile. '
                'Edit the existing profile instead.'
            )
        return account


class WelfareAssessmentForm(StyledModelForm):
    class Meta:
        model = WelfareAssessment
        fields = ['ofw', 'status', 'risk_level', 'assessment_date', 'assessor', 'notes']

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['status'].help_text = (
            'Observed condition at this assessment. Stable: no action needed. '
            'Needs Assistance: follow up within 3 days. '
            'In Danger: act immediately. Repatriated: no longer abroad. '
            'Unreachable: no contact yet, please verify.'
        )
        self.fields['risk_level'].help_text = (
            'Urgency of this assessment: Low, Medium, High, or Critical.'
        )

    def clean(self):
        cleaned = super().clean()
        ofw = cleaned.get('ofw')
        if (ofw is not None and self.user is not None
                and not (self.user.is_superuser or self.user.is_staff)
                and ofw.user_id != self.user.id):
            raise ValidationError('You can only assess OFWs that belong to you.')
        agency = agency_for_user(self.user) if self.user is not None else None
        if agency is not None and ofw is not None and ofw.agency_org_id != agency.id:
            raise ValidationError('You can only assess OFWs assigned to your agency.')
        return cleaned


class CheckInForm(StyledModelForm):
    class Meta:
        model = CheckIn
        fields = [
            'ofw', 'checkin_date', 'method', 'condition', 'contact_person', 'notes',
        ]

    def clean(self):
        cleaned = super().clean()
        ofw = cleaned.get('ofw')
        if (ofw is not None and self.user is not None
                and not (self.user.is_superuser or self.user.is_staff)
                and ofw.user_id != self.user.id):
            raise ValidationError('You can only log check-ins for OFWs that belong to you.')
        agency = agency_for_user(self.user) if self.user is not None else None
        if agency is not None and ofw is not None and ofw.agency_org_id != agency.id:
            raise ValidationError('You can only log check-ins for OFWs assigned to your agency.')
        return cleaned


class ConcernForm(StyledModelForm):
    class Meta:
        model = Concern
        fields = [
            'ofw', 'category', 'severity', 'status',
            'reported_date', 'description', 'resolved_date',
        ]

    def clean(self):
        cleaned = super().clean()
        ofw = cleaned.get('ofw')
        if (ofw is not None and self.user is not None
                and not (self.user.is_superuser or self.user.is_staff)
                and ofw.user_id != self.user.id):
            raise ValidationError('You can only report concerns for OFWs that belong to you.')
        agency = agency_for_user(self.user) if self.user is not None else None
        if agency is not None and ofw is not None and ofw.agency_org_id != agency.id:
            raise ValidationError('You can only report concerns for OFWs assigned to your agency.')
        return cleaned

    def save(self, commit=True):
        obj = super().save(commit=False)
        # Title is no longer typed by staff; derive it from the report so the
        # portal and the dashboard show the same label.
        obj.title = obj.build_title()
        # Keep the resolution date in step with the status chosen in the form.
        # The detail-page status control already does this, so both routes now
        # produce the same record.
        if obj.status == Concern.Status.RESOLVED:
            if not obj.resolved_date:
                obj.resolved_date = timezone.localdate()
        else:
            obj.resolved_date = None
        if commit:
            obj.save()
            self.save_m2m()
        return obj


class OFWOwnerChoiceField(forms.ModelChoiceField):
    """Label OFW accounts with the profile name staff recognise."""

    def label_from_instance(self, obj):
        profile = next(iter(obj.ofw_profiles.all()), None)
        if profile and profile.full_name:
            return f'{profile.full_name} ({obj.get_username()})'
        return obj.get_username()


class EmergencyContactForm(PhoneNumberMixin, StyledModelForm):
    # Declared explicitly so forms.URLField gets assume_scheme (models.URLField
    # can't pass it, and Django 5.x warns when the scheme is left implicit).
    website = forms.URLField(
        required=False,
        assume_scheme='https',
        help_text='Official website (leave blank to use the default for this type)',
    )
    user = OFWOwnerChoiceField(
        queryset=get_user_model().objects.none(),
        required=False,
        label='Belongs to OFW',
        help_text=(
            'Optional. Select the OFW who owns this contact. Leave blank for '
            'shared hotlines or staff-only records.'
        ),
    )

    class Meta:
        model = EmergencyContact
        fields = [
            'name', 'contact_type', 'user', 'relationship', 'country', 'city',
            'phone', 'email', 'website', 'address', 'notes',
        ]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        owner_qs = (
            get_user_model().objects
            .filter(ofw_profiles__isnull=False)
            .prefetch_related('ofw_profiles')
            .distinct()
            .order_by('first_name', 'last_name', 'username')
        )
        if not is_global_staff(self.user):
            agency = agency_for_user(self.user)
            owner_qs = (
                owner_qs.filter(ofw_profiles__agency_org=agency)
                if agency is not None else owner_qs.none()
            )
        self.fields['user'].queryset = owner_qs
        self.fields['country'].help_text = (
            'Deployment country this contact applies to (e.g. Saudi Arabia). '
            'OFWs deployed there see it under their local hotlines. '
            'Use "Philippines" for national hotlines.'
        )
        self.fields['country'].widget.attrs.update({
            'list': 'crud-country-options',
            'autocomplete': 'off',
            'placeholder': 'Start typing a country',
        })
        self.fields['contact_type'].widget.attrs.update({
            'data-public-types': ','.join(EmergencyContact.PUBLIC_TYPES),
        })
        self.fields['city'].label = 'City / Area'
        self.fields['city'].widget.attrs.update({
            'list': 'crud-city-options',
            'autocomplete': 'off',
            'placeholder': 'Start typing a city',
            'data-cities-url': 'ofw:contact_cities',
        })
        self.fields['city'].help_text = (
            'Optional. City or area covered by this contact (e.g. Riyadh). '
            'Shown to OFWs so offices in the same country are easy to tell apart.'
        )
        # Country names are suggested from the same dataset used by OFW
        # profiles, so staff pick the exact spelling that hotline matching uses.
        self.datalists = {'country': COUNTRY_CHOICES}

    def clean_country(self):
        return canonical_country(self.cleaned_data.get('country', ''))

    def clean(self):
        cleaned = super().clean()
        # Guard new records only.  Legacy duplicates stay editable so staff can
        # merge or correct them instead of being blocked by the validation.
        if self.instance.pk:
            return cleaned

        name = (cleaned.get('name') or '').strip()
        phone = re.sub(r'[^\d+]', '', cleaned.get('phone') or '')
        if not name or not phone:
            return cleaned

        contact_type = cleaned.get('contact_type') or ''
        owner = cleaned.get('user')
        candidates = EmergencyContact.objects.filter(
            name__iexact=name,
            contact_type=contact_type,
        )
        if owner is not None:
            candidates = candidates.filter(user=owner)
        else:
            candidates = candidates.filter(user__isnull=True)

        for existing in candidates.only('phone'):
            if re.sub(r'[^\d+]', '', existing.phone or '') == phone:
                raise ValidationError(
                    'A contact with this name and number already exists. '
                    'Edit the existing record instead of adding a duplicate.'
                )
        return cleaned


class MonitoringReportForm(StyledModelForm):
    class Meta:
        model = MonitoringReport
        fields = [
            'title', 'report_type', 'period_start', 'period_end', 'country',
            'agency', 'summary', 'status', 'attachment',
        ]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if 'agency' in self.fields:
            if is_global_staff(self.user):
                self.fields['agency'].queryset = Agency.objects.filter(
                    is_active=True
                ).order_by('name')
                self.fields['agency'].empty_label = 'No agency (global report)'
                self.fields['agency'].help_text = (
                    'Administrators can file a report for any agency or leave '
                    'it unassigned for a global report.'
                )
            else:
                agency = (
                    agency_for_user(self.user)
                    if self.user is not None else None
                )
                self.fields['agency'].queryset = (
                    Agency.objects.filter(pk=agency.pk)
                    if agency is not None else Agency.objects.none()
                )
                self.fields['agency'].initial = agency
                self.fields['agency'].help_text = (
                    'Reports created by an agency account are automatically '
                    'tagged with that agency.'
                )
            self.fields['agency'].required = False

    def clean(self):
        cleaned = super().clean()
        start = cleaned.get('period_start')
        end = cleaned.get('period_end')
        if start and end and end < start:
            raise ValidationError('Period end must not be earlier than period start.')
        return cleaned

    def clean_attachment(self):
        attachment = self.cleaned_data.get('attachment')
        if not attachment or attachment is False:
            return attachment

        name = getattr(attachment, 'name', '') or ''
        extension = os.path.splitext(name)[1].lower()
        if extension not in MonitoringReport.ATTACHMENT_EXTENSIONS:
            raise ValidationError(
                'Upload a PDF, Word, Excel, CSV, TXT or image file.'
            )
        if attachment.size > MonitoringReport.ATTACHMENT_MAX_SIZE:
            raise ValidationError('The attachment must be 10 MB or smaller.')
        return attachment


class OFWPortalProfileForm(PassportNumberMixin, PhoneNumberMixin, StyledModelForm):
    """Fields an OFW may maintain on their own profile.

    Welfare status and case remarks stay under management control, so they are
    intentionally excluded here.
    """

    class Meta:
        model = OFWProfile
        fields = [
            'profile_picture',
            'first_name', 'middle_name', 'last_name', 'suffix', 'passport_number', 'birth_date', 'age', 'sex',
            'contact_number', 'email', 'permanent_address', 'country',
            'city_abroad', 'employer_name', 'occupation',
            'deployment_date', 'contract_end_date',
        ]
        labels = {
            'middle_name': 'Middle Name (Optional)',
            'suffix': 'Suffix (Optional)',
        }
        widgets = {
            'profile_picture': forms.ClearableFileInput(attrs={
                'accept': 'image/jpeg,image/png,image/webp,image/gif',
            }),
            'country': forms.TextInput(attrs={
                'list': 'country-options',
                'autocomplete': 'off',
                'placeholder': 'Select or type your country',
            }),
            'city_abroad': forms.TextInput(attrs={
                'list': 'city-options',
                'autocomplete': 'off',
                'placeholder': 'Select or type your city',
            }),
            'passport_number': forms.TextInput(attrs={
                'maxlength': '20',
                'placeholder': 'e.g. P1234567A',
            }),
            'contact_number': forms.TextInput(attrs={
                'maxlength': '20',
                'placeholder': '+63 917 000 0000',
            }),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # Choices are suggestions only (datalist), so keep the free-text inputs
        # styled consistently with the rest of the form.
        self.fields['city_abroad'].help_text = (
            'City or area in your country of deployment.'
        )
        self.fields['profile_picture'].help_text = (
            'JPG, PNG, WEBP or GIF. Maximum 5 MB. Leave empty to keep your '
            'current photo.'
        )
        self.fields['passport_number'].help_text = (
            'Maximum 20 characters. Letters and numbers only.'
        )
        self.fields['contact_number'].help_text = (
            'Maximum 20 characters. Example: +63 917 000 0000.'
        )

        # An OFW who registered without an agency link can pick one here so
        # their records become visible to that agency's dashboard.  Profiles
        # that already belong to an agency keep a fixed, read-only link and do
        # not get this field.
        if self.instance.agency_org_id is None:
            agencies = Agency.objects.filter(is_active=True).order_by('name')
            if agencies.exists():
                self.fields['agency_org'] = forms.ModelChoiceField(
                    queryset=agencies,
                    required=False,
                    label='Agency / Partner Office',
                    empty_label="I don't know yet / not listed",
                    help_text=(
                        'Choose the recruitment agency or partner office that '
                        'handles your deployment so their team can see your '
                        'records and support you.'
                    ),
                    widget=forms.Select(attrs={'class': 'form-select'}),
                )

    def clean_profile_picture(self):
        picture = self.cleaned_data.get('profile_picture')
        if not picture or picture is False:
            return picture

        extension = os.path.splitext(picture.name)[1].lower()
        if extension not in OFWProfile.PROFILE_PICTURE_EXTENSIONS:
            raise ValidationError(
                'Upload a JPG, PNG, WEBP or GIF image.'
            )
        if picture.size > OFWProfile.PROFILE_PICTURE_MAX_SIZE:
            raise ValidationError('Your profile picture must be 5 MB or smaller.')
        return picture


class OFWSelfCheckInForm(StyledModelForm):
    """Self-service check-in: the OFW reports their own condition."""

    class Meta:
        model = CheckIn
        fields = ['method', 'condition', 'contact_person', 'notes']

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['contact_person'].label = 'Who you called / who called you'
        self.fields['contact_person'].help_text = (
            'Optional. Name of the person you called, or who called/messaged '
            'you (e.g. your manager, a family member, OWWA staff).'
        )


class FamilyContactForm(PhoneNumberMixin, StyledModelForm):
    """An OFW adds a family member as their own emergency contact directly."""

    class Meta:
        model = EmergencyContact
        fields = ['name', 'relationship', 'phone', 'email', 'address', 'notes']
        widgets = {
            'name': forms.TextInput(attrs={'placeholder': 'Full name of your family member'}),
            'relationship': forms.TextInput(attrs={'placeholder': 'e.g. Spouse, Parent, Sibling'}),
            'phone': forms.TextInput(attrs={'placeholder': '+63 917 000 0000'}),
            'address': forms.TextInput(attrs={'placeholder': 'Home address in the Philippines'}),
            'notes': forms.Textarea(attrs={
                'rows': 2,
                'placeholder': 'Anything the team should know (optional)',
            }),
        }
        labels = {
            'name': 'Family Member Name',
            'phone': 'Contact Number',
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['notes'].required = False
        self.fields['email'].required = False
        self.fields['address'].required = False

    def save(self, commit=True):
        obj = super().save(commit=False)
        if not obj.pk:
            obj.contact_type = EmergencyContact.ContactType.FAMILY
        if commit:
            obj.save()
        return obj


class OFWSelfConcernForm(StyledModelForm):
    """Self-service concern report submitted by an OFW."""

    proof_files = MultipleFileField(
        required=False,
        label='Photo / Video Proof',
        help_text=(
            'Tap "Open Camera" to take a photo or record a video with your '
            'phone or PC webcam, or upload existing photos/videos as proof '
            '(e.g. evidence of maltreatment). '
            f'Up to {ConcernProof.MAX_FILES} files, '
            f'{ConcernProof.MAX_FILE_SIZE // (1024 * 1024)} MB each. '
            'Accepted: JPG, PNG, GIF, WEBP, MP4, MOV, WEBM, etc.'
        ),
        widget=MultipleFileInput(attrs={
            'class': 'visually-hidden',
            'tabindex': '-1',
            'accept': ','.join(
                list(ConcernProof.IMAGE_EXTENSIONS) + list(ConcernProof.VIDEO_EXTENSIONS)
            ),
            'data-max-files': ConcernProof.MAX_FILES,
            'data-max-size': ConcernProof.MAX_FILE_SIZE,
        }),
    )

    class Meta:
        model = Concern
        fields = ['category', 'severity', 'description']

    def clean_proof_files(self):
        files = self.cleaned_data.get('proof_files') or []
        if len(files) > ConcernProof.MAX_FILES:
            raise ValidationError(
                f'You can attach at most {ConcernProof.MAX_FILES} proof files.'
            )
        allowed = ConcernProof.IMAGE_EXTENSIONS + ConcernProof.VIDEO_EXTENSIONS
        for f in files:
            ext = os.path.splitext(f.name)[1].lower()
            if ext not in allowed:
                raise ValidationError(
                    f'"{f.name}" is not an accepted file type. '
                    'Only photos and videos are allowed as proof.'
                )
            if f.size > ConcernProof.MAX_FILE_SIZE:
                raise ValidationError(
                    f'"{f.name}" is larger than '
                    f'{ConcernProof.MAX_FILE_SIZE // (1024 * 1024)} MB.'
                )
        return files


class SafeLocationSuggestionForm(PhoneNumberMixin, StyledModelForm):
    """An OFW suggests a new safe place for admin approval."""

    phone_max_length = 60
    phone_allow_lists = True

    class Meta:
        model = SafeLocationSuggestion
        fields = [
            'name', 'location_type', 'country', 'city', 'address',
            'phone', 'latitude', 'longitude', 'notes',
        ]


class OFWOfflineNoticeForm(forms.Form):
    """Declare a short offline window so warnings do not become false alarms."""

    until = forms.DateField(
        label='Offline until',
        widget=forms.DateInput(attrs={'type': 'date', 'class': 'form-control'}),
        help_text='Up to 30 days ahead. Warnings pause until this date.',
    )
    note = forms.CharField(
        label='Reason (optional)',
        max_length=200,
        required=False,
        widget=forms.TextInput(attrs={
            'class': 'form-control',
            'placeholder': 'e.g. At sea, no signal until Friday',
        }),
    )

    def clean_until(self):
        from datetime import timedelta

        until = self.cleaned_data['until']
        today = timezone.localdate()
        if until < today:
            raise ValidationError('Choose today or a future date.')
        if until > today + timedelta(days=30):
            raise ValidationError('Choose a date within the next 30 days.')
        return until


class OFWPoliceRequestForm(forms.Form):
    """A short message from an OFW asking the agency to contact police."""

    message = forms.CharField(
        label='What happened?',
        widget=forms.Textarea(attrs={
            'class': 'form-control',
            'rows': 3,
            'placeholder': 'Briefly describe the situation so your agency can act.',
        }),
        max_length=1000,
    )

    def clean_message(self):
        message = (self.cleaned_data['message'] or '').strip()
        if len(message) < 10:
            raise ValidationError('Add a little more detail (at least 10 characters).')
        return message
