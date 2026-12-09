from rest_framework import serializers
from .models import Vendor, RateContract

class VendorSerializer(serializers.ModelSerializer):
    id = serializers.CharField(required=False)
    compliance_expiry = serializers.DateField(required=False)
    site_name = serializers.CharField(source='site.name', read_only=True)
    
    class Meta:
        model = Vendor
        fields = '__all__'

class RateContractSerializer(serializers.ModelSerializer):
    class Meta:
        model = RateContract
        fields = '__all__'
