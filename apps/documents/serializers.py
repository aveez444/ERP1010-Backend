# apps/documents/serializers.py

from rest_framework import serializers
from .models import CompanyDocument


class CompanyDocumentSerializer(serializers.ModelSerializer):
    category_display = serializers.CharField(source='get_category_display', read_only=True)
    file_url = serializers.SerializerMethodField()
    is_active = serializers.BooleanField(default=True, required=False)

    class Meta:
        model = CompanyDocument
        fields = [
            'id',
            'title',
            'category',
            'category_display',
            'description',
            'file',
            'file_url',
            'file_type',
            'file_size',
            'version',
            'is_active',
            'created_at',
            'updated_at',
        ]
        read_only_fields = ['id', 'file_url', 'file_type', 'file_size', 'created_at', 'updated_at']

    def get_file_url(self, obj):
        if obj.file:
            request = self.context.get('request')
            if request:
                return request.build_absolute_uri(obj.file.url)
            return obj.file.url
        return None
