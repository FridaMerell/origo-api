"""Sound recording serializers."""
from urllib.parse import urlsplit

from rest_framework import serializers

from tempus.models import Observation, Recording, Species

from .checklists import ObservationSpeciesDetailSerializer
from .species import SpeciesReferenceField


class RecordingSerializer(serializers.ModelSerializer):
    user = serializers.PrimaryKeyRelatedField(read_only=True)
    username = serializers.CharField(source="user.username", read_only=True)
    first_name = serializers.CharField(source="user.first_name", read_only=True)
    last_name = serializers.CharField(source="user.last_name", read_only=True)
    # Only the uploader may change or delete a recording; decided here, not in the frontend.
    editable = serializers.SerializerMethodField()
    species = SpeciesReferenceField(
        queryset=Species.objects.all(),
        allow_null=True,
        required=False,
        style={"base_template": "input.html"},
    )
    species_detail = ObservationSpeciesDetailSerializer(source="species", read_only=True)
    observation = serializers.PrimaryKeyRelatedField(
        queryset=Observation.objects.all(), allow_null=True, required=False
    )

    class Meta:
        model = Recording
        fields = [
            "id",
            "user",
            "username",
            "first_name",
            "last_name",
            "editable",
            "url",
            "species",
            "species_detail",
            "observation",
            "created_at",
        ]
        read_only_fields = ["id", "user", "created_at"]

    def get_editable(self, recording):
        return recording.user_id == self.context["request"].user.pk

    def validate_url(self, value):
        """Recordings are uploaded into the user's own recordings folder."""
        user = self.context["request"].user
        if f"/tempus/{user.pk}/recordings/" not in urlsplit(value).path:
            raise serializers.ValidationError("The recording must lie in your own recordings folder.")
        return value

    def validate_observation(self, observation):
        user = self.context["request"].user
        if observation is not None and observation.user_id != user.pk:
            raise serializers.ValidationError("The observation must belong to you.")
        return observation

    def validate(self, attrs):
        species = attrs["species"] if "species" in attrs else getattr(self.instance, "species", None)
        observation = (
            attrs["observation"] if "observation" in attrs else getattr(self.instance, "observation", None)
        )
        if observation is not None and observation.species_id != getattr(species, "pk", None):
            raise serializers.ValidationError(
                {"observation": "The observation must be of the recording's species."}
            )
        return attrs
