from rest_framework import serializers

from sigishund.models import Nickname, SiggePhoto


class SiggePhotoSerializer(serializers.ModelSerializer):
    uploaded_by = serializers.PrimaryKeyRelatedField(read_only=True)
    uploaded_by_name = serializers.SerializerMethodField()

    class Meta:
        model = SiggePhoto
        fields = [
            "id", "path", "thumbnail_path", "uploaded_by", "uploaded_by_name",
            "created_at", "last_featured_on",
        ]
        read_only_fields = ["created_at", "last_featured_on"]

    def get_uploaded_by_name(self, obj):
        return obj.uploaded_by.first_name or obj.uploaded_by.username

    def validate(self, attrs):
        # Only paths the shared upload route puts in Sigishund's folder.
        for field in ("path", "thumbnail_path"):
            if not attrs[field].startswith("sigishund/"):
                raise serializers.ValidationError({field: "The file must be in the sigishund folder."})
        return attrs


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
