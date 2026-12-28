class OrderProcessor:
    def get_refund_amount(self, order_id, days_since_purchase):
        """Calculate refund amount based on return policy."""
        order = self.processed_orders[order_id]
        if not order:
            raise ValueError(f"Order {order_id} not found")

        if days_since_purchase < 30:
            return order['total']
        elif days_since_purchase <= 60:
            return order['total'] * 0.5
        else:
            return 0
