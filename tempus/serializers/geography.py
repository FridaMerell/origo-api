"""Geographic reference-data serializers."""
from rest_framework import serializers

from geodata import areas
from tempus.models import GeoArea
from tempus.models.geography import Locale


class GeoAreaSerializer(serializers.ModelSerializer):
    class Meta:
        model = GeoArea
        fields = ["id", "name", "kind", "country_code", "geometry"]
        read_only_fields = ["id"]

    def validate_geometry(self, value):
        if not isinstance(value, dict):
            raise serializers.ValidationError("Must be a GeoJSON geometry object.")
        if value.get("type") != "MultiPolygon":
            raise serializers.ValidationError('GeoJSON type must be "MultiPolygon".')
        if "coordinates" not in value:
            raise serializers.ValidationError("GeoJSON coordinates are required.")
        return value

class LocaleSerializer(serializers.ModelSerializer):
    user = serializers.PrimaryKeyRelatedField(read_only=True)
    editable = serializers.SerializerMethodField()

    class Meta:
        model = Locale
        fields = ["id","name","geometry",  "user", "is_private", "editable"]

    def get_editable(self, locale):
        return locale.user_id == self.context["request"].user.pk


    def validate_geometry(self, value):
        if not isinstance(value, dict):
            raise serializers.ValidationError("Not a GeoJSON object")
        if value.get("type") != "MultiPolygon":
            raise serializers.ValidationError('GeoJSON type must be "MultiPolygon".')
        if "coordinates" not in value:
            raise serializers.ValidationError("GeoJSON coordinates are required.")
        try:
            areas.check_area(value)
        except areas.AreaTooLarge as exc:
            raise serializers.ValidationError(str(exc)) from exc
        except (TypeError, ValueError, KeyError) as exc:
            raise serializers.ValidationError("Not a valid GeoJSON geometry.") from exc
        return value
