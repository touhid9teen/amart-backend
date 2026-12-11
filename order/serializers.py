from rest_framework import serializers
from .models import Order, OrderItem
from store.models import Product
from decimal import Decimal
from django.db import transaction

DELIVERY_CHARGE = Decimal("40.00")

class OrderItemSerializer(serializers.ModelSerializer):
    product_id = serializers.IntegerField(write_only=True, min_value=1)
    quantity = serializers.IntegerField(min_value=1, max_value=100)
    product = serializers.SerializerMethodField(read_only=True)

    class Meta:
        model = OrderItem
        fields = ['id', 'product_id', 'product', 'quantity']

    def get_product(self, obj):
        return {
            'id': obj.product.id,
            'name': obj.product.name,
            'image': obj.product.image or '',
            'price': obj.product.sellingPice
        }

    def create(self, validated_data):
        product_id = validated_data.pop('product_id')
        product = Product.objects.get(id=product_id)
        return OrderItem(product=product, **validated_data)

class OrderSerializer(serializers.ModelSerializer):
    items = OrderItemSerializer(many=True)
    first_name = serializers.CharField(write_only=True, max_length=80)
    last_name = serializers.CharField(write_only=True, max_length=80)
    phone = serializers.CharField(write_only=True, max_length=16)
    city = serializers.CharField(write_only=True, max_length=100, required=False, allow_blank=True)
    area = serializers.CharField(write_only=True, max_length=100, required=False, allow_blank=True)
    postal_code = serializers.CharField(write_only=True, max_length=10, required=False, allow_blank=True)

    class Meta:
        model = Order
        fields = [
            'id', 'order_id', 'user', 'created_at', 'address',
            'total_amount', 'delivery_charge', 'status', 'order_notes', 'items',
            'first_name', 'last_name', 'phone', 'city', 'area', 'postal_code',
        ]
        read_only_fields = [
            'user', 'created_at', 'status', 'order_id',
            'total_amount', 'delivery_charge',
        ]

    def validate_address(self, value):
        value = value.strip()
        if not value:
            raise serializers.ValidationError('Delivery address is required.')
        if len(value) > 255:
            raise serializers.ValidationError('Delivery address must be 255 characters or fewer.')
        return value

    def validate_phone(self, value):
        import re
        if not re.fullmatch(r'(?:01[3-9]\d{8}|\+8801[3-9]\d{8})', value.strip()):
            raise serializers.ValidationError('Enter a valid Bangladesh mobile number.')
        return value.strip()

    def validate_postal_code(self, value):
        import re
        if value and not re.fullmatch(r'\d{4,10}', value.strip()):
            raise serializers.ValidationError('Enter a valid postal code.')
        return value.strip()

    def validate_items(self, items):
        if not items:
            raise serializers.ValidationError('Add at least one item to your order.')
        product_ids = [item['product_id'] for item in items]
        if len(product_ids) != len(set(product_ids)):
            raise serializers.ValidationError('Each product may appear only once.')
        return items

    @transaction.atomic
    def create(self, validated_data):
        items_data = validated_data.pop('items')
        request = self.context.get('request')

        if not request or not hasattr(request, 'user') or not request.user.is_authenticated:
            raise serializers.ValidationError('User must be authenticated to create an order.')

        contact = [
            f"{validated_data.pop('first_name')} {validated_data.pop('last_name')}",
            validated_data.pop('phone'),
            validated_data.pop('address'),
            validated_data.pop('area'),
            validated_data.pop('city'),
            validated_data.pop('postal_code', ''),
        ]
        validated_data['address'] = ', '.join(part for part in contact if part).strip()
        if len(validated_data['address']) > 255:
            raise serializers.ValidationError({'address': 'Delivery details must be 255 characters or fewer.'})

        product_ids = [item['product_id'] for item in items_data]
        products = Product.objects.select_for_update().filter(
            id__in=product_ids, is_active=True, status='active'
        ).order_by('pk')
        products_by_id = {product.id: product for product in products}
        if len(products_by_id) != len(product_ids):
            raise serializers.ValidationError({'items': 'One or more products are unavailable.'})

        subtotal = Decimal('0.00')
        order_items = []
        for item_data in items_data:
            product = products_by_id[item_data['product_id']]
            quantity = item_data['quantity']
            if quantity > product.stock:
                raise serializers.ValidationError({
                    'items': f'Only {product.stock} of {product.name} are currently available.'
                })
            subtotal += product.sellingPice * quantity
            product.stock -= quantity
            product.save(update_fields=['stock'])
            order_items.append(OrderItem(product=product, quantity=quantity))

        order = Order.objects.create(
            user=request.user,
            total_amount=subtotal + DELIVERY_CHARGE,
            delivery_charge=DELIVERY_CHARGE,
            **validated_data,
        )
        for item in order_items:
            item.order = order
        OrderItem.objects.bulk_create(order_items)

        return order
