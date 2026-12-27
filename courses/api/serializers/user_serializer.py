from django.contrib import auth
from rest_framework import serializers


class UserSerializer(serializers.ModelSerializer):
    # any teacher can receive this for any user, so names only
    class Meta:
        model = auth.get_user_model()
        fields = ("id", "first_name", "last_name")
