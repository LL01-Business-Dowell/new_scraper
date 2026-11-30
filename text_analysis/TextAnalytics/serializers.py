from rest_framework import serializers
import json
import wave
from django.http import QueryDict
from rest_framework import serializers

class TextSerializer(serializers.Serializer):
    text = serializers.CharField(required=True)
    target_language = serializers.CharField(required=False, allow_blank=True, default="English")

class MetaDataSerializer(serializers.Serializer):
    qrId = serializers.CharField(required=True)
    client = serializers.CharField(required=True)
    feedback_id = serializers.CharField(required=True)
    room_number = serializers.CharField(required=True)
    urgency_status = serializers.ChoiceField(choices=["high", "medium", "low"], required=True)
    is_resolved = serializers.BooleanField(required=True)
    last_updated = serializers.CharField(required=False, allow_blank=True, default="")



ALLOWED_AUDIO_TYPES = {
    "audio/wav",
    "audio/x-wav",
    "audio/wave",
    "audio/mpeg",
    "audio/mp3",
    "audio/aiff",
    "audio/x-aiff",
    "audio/webm",
}
ALLOWED_AUDIO_EXTENSIONS = {".wav", ".mp3", ".aiff", ".aif", ".webm"}

MAX_FILE_SIZE_BYTES = 100 * 1024 * 1024  # 100 MB to accommodate uncompressed WAV files
def _is_valid_wav(file_obj) -> bool:
    """Verify RIFF/WAVE container structure without mutating file stream position."""
    pos = file_obj.tell() if hasattr(file_obj, "tell") else None
    try:
        file_obj.seek(0)
        with wave.open(file_obj, "rb") as wav_reader:
            return wav_reader.getnframes() > 0 and wav_reader.getframerate() > 0
    except (wave.Error, EOFError, OSError):
        return False
    finally:
        if pos is not None and hasattr(file_obj, "seek"):
            file_obj.seek(pos)
class AudioTranscriptionRequestSerializer(serializers.Serializer):
    audio = serializers.FileField()
    language_codes = serializers.ListField(
        child=serializers.CharField(max_length=20),
        required=False,
        allow_empty=True,
        default=list,
    )
    custom_vocabulary = serializers.ListField(
        child=serializers.CharField(max_length=120),
        required=False,
        allow_empty=True,
        default=list,
    )
    mode = serializers.ChoiceField(
        choices=["verbatim", "smart"],
        required=False,
        default="verbatim",
    )
    diarization = serializers.BooleanField(required=False, default=False)

    def to_internal_value(self, data):
        if isinstance(data, QueryDict):
            normalized = {}
            for key in data.keys():
                values = data.getlist(key)
                normalized[key] = values[-1] if len(values) == 1 else values
        else:
            normalized = dict(data)

        for list_field in ("language_codes", "custom_vocabulary"):
            val = normalized.get(list_field)
            if val is None or val == "":
                normalized[list_field] = []
            elif isinstance(val, str):
                raw = val.strip()
                try:
                    parsed = json.loads(raw)
                    if isinstance(parsed, list):
                        normalized[list_field] = [str(item) for item in parsed if item is not None]
                    elif isinstance(parsed, str):
                        normalized[list_field] = [parsed]
                except (json.JSONDecodeError, TypeError):
                    normalized[list_field] = [
                        item.strip() for item in raw.split(",") if item.strip()
                    ]

        if isinstance(normalized.get("diarization"), str):
            normalized["diarization"] = normalized["diarization"].lower() in ("true", "1", "yes")

        return super().to_internal_value(normalized)

    def validate_audio(self, file_obj):
        if file_obj.size > MAX_FILE_SIZE_BYTES:
            raise serializers.ValidationError("Audio file exceeds the 100 MB upload limit.")

        filename = (file_obj.name or "").lower()
        ext = f".{filename.rsplit('.', 1)[-1]}" if "." in filename else ""
        content_type = (file_obj.content_type or "").lower()

        if content_type and content_type not in ALLOWED_AUDIO_TYPES:
            raise serializers.ValidationError(
                f"Unsupported audio content type '{content_type}'. Use WAV, MP3, or AIFF."
            )
        if ext and ext not in ALLOWED_AUDIO_EXTENSIONS:
            raise serializers.ValidationError(
                f"Unsupported audio file extension '{ext}'. Use .wav, .mp3, or .aiff."
            )

        is_wav = ext == ".wav" or content_type in {"audio/wav", "audio/x-wav", "audio/wave"}
        if is_wav and not _is_valid_wav(file_obj):
            raise serializers.ValidationError(
                "Invalid or corrupted WAV file header (expected RIFF/WAVE with audio frames)."
            )

        return file_obj

    def validate(self, attrs):
        vocab = attrs.get("custom_vocabulary") or []
        diarization = attrs.get("diarization", False)
        mode = attrs.get("mode", "verbatim")

        if len(vocab) > 1000:
            raise serializers.ValidationError(
                {"custom_vocabulary": "At most 1,000 terms are supported."}
            )
        if vocab and diarization:
            raise serializers.ValidationError(
                "custom_vocabulary and diarization cannot be used in the same request."
            )
        if diarization and mode != "verbatim":
            raise serializers.ValidationError(
                {"mode": "Speaker diarization requires mode='verbatim'."}
            )
        return attrs