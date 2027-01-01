import datetime

from rest_framework import serializers

from sigishund import daily
from sigishund.models import Nickname, SiggePhoto

# Sigges födelsedag; ingen bild av honom är äldre.
BORN = datetime.date(2011, 12, 11)


class SiggePhotoSerializer(serializers.ModelSerializer):
    uploaded_by = serializers.PrimaryKeyRelatedField(read_only=True)
    uploaded_by_name = serializers.SerializerMethodField()

    class Meta:
        model = SiggePhoto
        fields = [
            "id", "path", "thumbnail_path", "uploaded_by", "uploaded_by_name",
            "created_at", "taken_on", "last_featured_on",
        ]
        read_only_fields = ["created_at", "last_featured_on"]

    def get_uploaded_by_name(self, obj):
        return obj.uploaded_by.username

    def to_representation(self, instance):
        # Bilderna går att se utan inloggning, men vem som lagt in dem visas bara för inloggade.
        data = super().to_representation(instance)
        request = self.context.get("request")
        if request is None or not request.user.is_authenticated:
            data.pop("uploaded_by")
            data.pop("uploaded_by_name")
        return data

    def validate(self, attrs):
        # Only paths the shared upload route puts in Sigishund's folder.
        for field in ("path", "thumbnail_path"):
            if not attrs[field].startswith("sigishund/"):
                raise serializers.ValidationError({field: "The file must be in the sigishund folder."})
        return attrs


class SiggePhotoDateSerializer(serializers.ModelSerializer):
    """Bara dagen bilden togs, för bilder vars fil inte säger det (till exempel från Snapchat)."""

    class Meta:
        model = SiggePhoto
        fields = ["taken_on"]
        extra_kwargs = {"taken_on": {"required": True, "allow_null": False}}

    def validate_taken_on(self, value):
        if value < BORN:
            raise serializers.ValidationError("Dagen är före Sigges födelsedag.")
        if value > daily.local_today():
            raise serializers.ValidationError("Dagen har inte varit än.")
        return value


class NicknameSerializer(serializers.ModelSerializer):
    added_by = serializers.PrimaryKeyRelatedField(read_only=True)

    class Meta:
        model = Nickname
        fields = ["id", "name", "added_by", "created_at"]
        read_only_fields = ["created_at"]

    def validate_name(self, value):
        name = value.strip()
        if not name:
            raise serializers.ValidationError("The nickname may not be empty.")
        return name
