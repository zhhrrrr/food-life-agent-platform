package com.foodlife.trade.domain.order.service;

import com.foodlife.trade.domain.order.check.OrderCreateCheckChain;
import com.foodlife.trade.domain.order.model.CreateOrderCommand;
import com.foodlife.trade.domain.order.model.DiningOrderEntity;
import com.foodlife.trade.domain.order.model.OrderCreateContext;
import com.foodlife.trade.domain.order.model.OrderPricingResult;
import com.foodlife.trade.domain.order.model.PackageTradeSnapshot;
import com.foodlife.trade.domain.order.coupon.model.UserCouponEntity;
import com.foodlife.trade.domain.order.coupon.service.CouponService;
import com.foodlife.trade.domain.order.port.IBusinessPackagePort;
import com.foodlife.trade.domain.order.pricing.NormalOrderPricingStrategy;
import com.foodlife.trade.domain.order.pricing.OrderPricingService;
import com.foodlife.trade.domain.order.repository.IOrderRepository;
import org.junit.jupiter.api.BeforeEach;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.api.extension.ExtendWith;
import org.mockito.InjectMocks;
import org.mockito.Mock;
import org.mockito.junit.jupiter.MockitoExtension;

import static org.junit.jupiter.api.Assertions.*;
import static org.mockito.Mockito.*;

@ExtendWith(MockitoExtension.class)
class OrderIdempotencyTest {
    @Mock IOrderRepository orders;
    @Mock OrderCreateCheckChain checks;
    @Mock CouponService coupons;
    @Mock IBusinessPackagePort business;
    @Mock OrderPricingService pricing;
    @InjectMocks OrderDomainService service;
    CreateOrderCommand command;
    DiningOrderEntity existing;

    @BeforeEach void setup() {
        command = new CreateOrderCommand();
        command.setUserId(7L);
        command.setPackageId(1L);
        command.setQuantity(2);
        command.setRequestId("stable-operation");
        existing = new DiningOrderEntity();
        existing.setId(42L);
        existing.setPackageId(1L);
        existing.setQuantity(2);
        existing.setPayAmount(3600L);
        existing.setOrderStatus("WAIT_PAY");
        existing.setTradeType("NORMAL");
    }

    @Test void replayReturnsOriginalOrderWithoutStockOrCouponActions() {
        when(orders.findOrderByRequestIdAndUserId("stable-operation", 7L)).thenReturn(existing);
        assertEquals(42L, service.createNormalOrder(command).getOrderId());
        assertEquals(42L, service.createNormalOrder(command).getOrderId());
        verify(orders, never()).saveOrder(any());
        verifyNoInteractions(checks);
    }

    @Test void sameKeyCannotChangeParameters() {
        when(orders.findOrderByRequestIdAndUserId("stable-operation", 7L)).thenReturn(existing);
        command.setQuantity(3);
        assertThrows(IllegalArgumentException.class, () -> service.createNormalOrder(command));
        verifyNoInteractions(checks);
    }

    @Test void invalidKeyFailsBeforeDatabaseOrRemoteCalls() {
        command.setRequestId("../unsafe");
        assertThrows(IllegalArgumentException.class, () -> service.createNormalOrder(command));
        verifyNoInteractions(orders, checks);
    }

    @Test void sameKeyCannotReplayAnotherPurchaseType() {
        existing.setTradeType("GROUP_BUY");
        when(orders.findOrderByRequestIdAndUserId("stable-operation", 7L)).thenReturn(existing);
        assertThrows(IllegalArgumentException.class, () -> service.createNormalOrder(command));
        verifyNoInteractions(checks, business);
    }

    @Test void authenticatedUserScopesTheLookup() {
        command.setUserId(8L);
        when(orders.findOrderByRequestIdAndUserId("stable-operation", 8L)).thenReturn(existing);
        service.createNormalOrder(command);
        verify(orders).findOrderByRequestIdAndUserId("stable-operation", 8L);
        verify(orders, never()).findOrderByRequestIdAndUserId(anyString(), eq(7L));
    }

    @Test void changedConfirmedPriceFailsBeforeStockOccupation() throws Exception {
        command.setExpectedUnitPrice(1800L);
        doAnswer(invocation -> {
            OrderCreateContext context = invocation.getArgument(0);
            PackageTradeSnapshot snapshot = new PackageTradeSnapshot();
            snapshot.setPrice(1900L);
            context.setPackageSnapshot(snapshot);
            return null;
        }).when(checks).checkNormalOrder(any());
        assertThrows(IllegalArgumentException.class, () -> service.createNormalOrder(command));
        verify(orders, never()).saveOrder(any());
        verifyNoInteractions(business);
    }

    @Test void previewUsesCheckoutPricingAndDoesNotReserveStockOrCoupon() throws Exception {
        PackageTradeSnapshot snapshot = setupPricing(1800L);
        UserCouponEntity coupon = new UserCouponEntity();
        coupon.setId(54L);
        coupon.setDiscountAmount(4000L);
        command.setUserCouponId(54L);
        when(coupons.validateCouponForOrder(54L, 7L, 3600L, snapshot)).thenReturn(coupon);

        OrderPricingResult result = service.previewNormalOrder(command, false);

        assertEquals(54L, result.getUserCouponId());
        assertEquals(3600L, result.getTotalAmount());
        assertEquals(0L, result.getPayAmount());
        verifyNoInteractions(orders, business);
        verify(coupons, never()).markCouponUsed(any(), any(), any());
    }

    @Test void changedConfirmedPayAmountFailsBeforeStockOccupation() throws Exception {
        PackageTradeSnapshot snapshot = setupPricing(1800L);
        UserCouponEntity coupon = new UserCouponEntity();
        coupon.setId(54L);
        coupon.setDiscountAmount(500L);
        command.setUserCouponId(54L);
        command.setExpectedPayAmount(2000L);
        when(coupons.validateCouponForOrder(54L, 7L, 3600L, snapshot)).thenReturn(coupon);

        assertThrows(IllegalArgumentException.class, () -> service.createNormalOrder(command));

        verifyNoInteractions(business);
        verify(orders, never()).saveOrder(any());
        verify(coupons, never()).markCouponUsed(any(), any(), any());
    }

    @Test void legacyAgentRecoveryCannotCreateANewZeroPayOrder() throws Exception {
        PackageTradeSnapshot snapshot = setupPricing(1800L);
        UserCouponEntity coupon = new UserCouponEntity();
        coupon.setId(54L);
        coupon.setDiscountAmount(3600L);
        command.setUserCouponId(54L);
        command.setRequirePositivePayAmount(true);
        when(coupons.validateCouponForOrder(54L, 7L, 3600L, snapshot)).thenReturn(coupon);

        assertThrows(IllegalArgumentException.class, () -> service.createNormalOrder(command));
        verifyNoInteractions(business);
        verify(orders, never()).saveOrder(any());
    }

    @Test void legacyAgentRecoveryReturnsAnAlreadyCreatedZeroPayOrder() {
        command.setRequirePositivePayAmount(true);
        existing.setPayAmount(0L);
        when(orders.findOrderByRequestIdAndUserId("stable-operation", 7L)).thenReturn(existing);

        assertEquals(42L, service.createNormalOrder(command).getOrderId());
        verifyNoInteractions(checks, coupons, business);
    }

    private PackageTradeSnapshot setupPricing(long unitPrice) throws Exception {
        PackageTradeSnapshot snapshot = new PackageTradeSnapshot();
        snapshot.setPrice(unitPrice);
        doAnswer(invocation -> {
            OrderCreateContext context = invocation.getArgument(0);
            context.setPackageSnapshot(snapshot);
            return null;
        }).when(checks).checkNormalOrder(any());
        when(pricing.calculate(any())).thenAnswer(invocation -> {
            OrderCreateContext context = invocation.getArgument(0);
            return new NormalOrderPricingStrategy().apply(context, context);
        });
        return snapshot;
    }
}
