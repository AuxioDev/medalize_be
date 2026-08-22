import logging
from io import BytesIO

from PIL import Image
from rest_framework import status
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError
from rest_framework.pagination import PageNumberPagination
from rest_framework.parsers import MultiPartParser
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.appointments.models import has_shared_appointment_history
from apps.core.i18n.errors import err
from apps.core.models import log_record_access
from apps.core.uploads import randomize_upload_filename
from apps.users.models import User
from apps.users.permissions import IsDoctor, IsPatient

from .models import MedicalRecord
from .serializers import (
    MedicalRecordCreateSerializer, MedicalRecordSerializer, PatientClinicalSummarySerializer,
)

logger = logging.getLogger(__name__)

# Larger than the diploma cap (10 MB) — multi-page scanned lab results run
# bigger than a single diploma photo/scan.
_MAX_RECORD_FILE_SIZE = 15 * 1024 * 1024


def _validate_and_prepare_file(file, request=None):
    """Validate the real file bytes (not client-supplied content_type/
    extension) and randomize the filename. Copied verbatim from
    apps.doctors.views.DiplomaUploadView.post — see there for the full
    rationale (real-bytes check + randomized filename close the same
    exploitable-Content-Type gap for records that it closed for diplomas)."""
    if file.size > _MAX_RECORD_FILE_SIZE:
        raise ValidationError({'file': err('common.file_too_large', request, max_mb=15)})

    header = file.read(8)
    file.seek(0)
    if header.startswith(b'%PDF-'):
        extension = 'pdf'
    else:
        try:
            img = Image.open(BytesIO(file.read()))
            if img.format not in ('JPEG', 'PNG'):
                raise ValidationError({'file': err('common.pdf_jpeg_png_only', request)})
            img.load()
            extension = 'jpg' if img.format == 'JPEG' else 'png'
        except ValidationError:
            raise
        except Exception:
            raise ValidationError({'file': err('common.pdf_jpeg_png_only', request)})
        finally:
            file.seek(0)

    randomize_upload_filename(file, extension)
    return file


class MedicalRecordListCreateView(APIView):
    permission_classes = [IsPatient]
    parser_classes = [MultiPartParser]

    def get_throttles(self):
        # Only scope-throttle POST (uploading) — GET (the patient's own
        # records list) stays under the generic `user` rate.
        if self.request.method == 'POST':
            self.throttle_scope = 'file_upload'
        return super().get_throttles()

    def get(self, request):
        records = (
            MedicalRecord.objects.filter(patient=request.user)
            .select_related('dependent')
            .order_by('-record_date', '-created_at')
        )
        paginator = PageNumberPagination()
        paginator.page_size = 20
        page = paginator.paginate_queryset(records, request)
        serializer = MedicalRecordSerializer(page, many=True, context={'request': request})
        return paginator.get_paginated_response(serializer.data)

    def post(self, request):
        file = request.FILES.get('file')
        if not file:
            raise ValidationError({'file': err('common.no_file_provided', request)})
        file = _validate_and_prepare_file(file, request)

        serializer = MedicalRecordCreateSerializer(data=request.data, context={'request': request})
        serializer.is_valid(raise_exception=True)

        validated_data = dict(serializer.validated_data)
        dependent = validated_data.pop('dependent_id', None)
        record = MedicalRecord.objects.create(
            patient=request.user, file=file, dependent=dependent, **validated_data
        )
        return Response(
            MedicalRecordSerializer(record, context={'request': request}).data,
            status=status.HTTP_201_CREATED,
        )


class MedicalRecordDetailView(APIView):
    permission_classes = [IsPatient]

    def _get(self, pk, patient):
        try:
            return MedicalRecord.objects.select_related('dependent').get(pk=pk, patient=patient)
        except MedicalRecord.DoesNotExist:
            raise NotFound()

    def get(self, request, pk):
        record = self._get(pk, request.user)
        # Passive audit trail — successful single-object retrieval only
        # (never on the list endpoint above). See apps.core.models.RecordAccessLog.
        log_record_access(request.user, record)
        return Response(
            MedicalRecordSerializer(record, context={'request': request}).data
        )

    def delete(self, request, pk):
        record = self._get(pk, request.user)
        # Clear the old file first so replaced/removed uploads don't
        # accumulate as orphans in Cloudinary (same pattern as
        # AvatarUploadView/DiplomaUploadView).
        if record.file:
            try:
                record.file.delete(save=False)
            except Exception:
                logger.warning('Failed to delete file for record %s', record.pk)
        record.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)


def _get_patient_or_404(patient_id):
    # patient_id already arrives as a parsed uuid.UUID — <uuid:patient_id>
    # in urls.py rejects anything else at the routing layer before this
    # view is even called (see MedicalRecordDetailView._get above, same
    # pattern for its <uuid:pk>).
    try:
        return User.objects.select_related('patient_profile').get(
            pk=patient_id, role=User.ROLE_PATIENT,
        )
    except User.DoesNotExist:
        raise NotFound()


def _require_shared_history(patient, doctor, request=None):
    if not has_shared_appointment_history(patient, doctor):
        raise PermissionDenied({
            'code': 'no_shared_history',
            'detail': err('records.no_shared_history', request),
        })


class PatientClinicalSummaryView(APIView):
    """A doctor's read-only view of one patient's clinical profile —
    allergies, chronic conditions, current medications, blood type. Closes
    the gap where a doctor prescribing medication only ever saw the
    patient's name (apps.appointments.serializers.PatientBriefSerializer)
    with zero clinical context. Gated on has_shared_appointment_history, the
    same "real relationship" bar apps.messaging uses to unlock a chat
    thread — a doctor can't browse an arbitrary patient's profile just by
    knowing their id."""

    permission_classes = [IsDoctor]

    def get(self, request, patient_id):
        patient = _get_patient_or_404(patient_id)
        _require_shared_history(patient, request.user, request)
        # One audit entry per view, not per record — this is a summary of
        # the patient's profile as a whole, not a specific document (see
        # apps.core.models.RecordAccessLog and its GenericForeignKey).
        log_record_access(request.user, patient.patient_profile)
        return Response(PatientClinicalSummarySerializer(patient).data)


class DoctorPatientRecordListView(APIView):
    """A doctor's read-only view of one patient's uploaded medical records
    (lab results, imaging, other documents) — same gating and audit
    approach as PatientClinicalSummaryView above, and the same shape as
    MedicalRecordListCreateView.get (the patient's own list), just scoped
    to `patient_id` from the URL instead of request.user."""

    permission_classes = [IsDoctor]

    def get(self, request, patient_id):
        patient = _get_patient_or_404(patient_id)
        _require_shared_history(patient, request.user, request)

        records = (
            MedicalRecord.objects.filter(patient=patient)
            .select_related('dependent')
            .order_by('-record_date', '-created_at')
        )
        paginator = PageNumberPagination()
        paginator.page_size = 20
        page = paginator.paginate_queryset(records, request)
        serializer = MedicalRecordSerializer(page, many=True, context={'request': request})
        return paginator.get_paginated_response(serializer.data)
