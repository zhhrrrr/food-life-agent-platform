package com.foodlife.trade.domain.order.coupon.service;

import com.foodlife.trade.domain.order.coupon.model.UserCouponEntity;
import com.foodlife.trade.domain.order.coupon.repository.ICouponRepository;
import com.foodlife.trade.domain.order.model.PackageTradeSnapshot;
import org.junit.jupiter.api.Test;

import java.time.LocalDateTime;
import java.util.List;

import static org.junit.jupiter.api.Assertions.assertSame;
import static org.junit.jupiter.api.Assertions.assertThrows;
import static org.mockito.Mockito.*;

class CouponSelectionTest {
    @Test
    void choosesBestValidCouponThatCanCompletePayment() {
        ICouponRepository repository = mock(ICouponRepository.class);
        CouponService service = new CouponService(repository);
        PackageTradeSnapshot snapshot = new PackageTradeSnapshot();
        snapshot.setPackageId(12L);
        snapshot.setShopId(32L);
        UserCouponEntity zeroPay = coupon(1, 3600);
        UserCouponEntity threshold = coupon(2, 3500);
        threshold.setThresholdAmount(3601L);
        UserCouponEntity expired = coupon(3, 3400);
        expired.setValidEndTime(LocalDateTime.now().minusDays(1));
        UserCouponEntity future = coupon(4, 3300);
        future.setValidStartTime(LocalDateTime.now().plusDays(1));
        UserCouponEntity wrongShop = coupon(5, 3200);
        wrongShop.setScopeType("SHOP");
        wrongShop.setScopeShopId(35L);
        UserCouponEntity wrongPackage = coupon(6, 3100);
        wrongPackage.setScopeType("PACKAGE");
        wrongPackage.setScopePackageId(14L);
        UserCouponEntity used = coupon(7, 3000);
        used.setCouponStatus("USED");
        UserCouponEntity best = coupon(8, 2900);
        best.setThresholdAmount(3600L);
        best.setScopeType(" package ");
        best.setScopePackageId(12L);
        UserCouponEntity validShop = coupon(9, 500);
        validShop.setScopeType("SHOP");
        validShop.setScopeShopId(32L);
        when(repository.listUnusedCouponsByDiscount(7L)).thenReturn(List.of(
                zeroPay, threshold, expired, future, wrongShop, wrongPackage, used, best, validShop));

        assertSame(best, service.findBestCouponForOrder(7L, 3600L, snapshot));
        verify(repository).listUnusedCouponsByDiscount(7L);
        verifyNoMoreInteractions(repository);

        when(repository.findUserCouponByIdAndUserId(5L, 7L)).thenReturn(wrongShop);
        assertThrows(IllegalArgumentException.class, () -> service.validateCouponForOrder(5L, 7L, 3600L, snapshot));
    }

    private static UserCouponEntity coupon(long id, long discount) {
        UserCouponEntity coupon = new UserCouponEntity();
        coupon.setId(id);
        coupon.setCouponStatus("UNUSED");
        coupon.setThresholdAmount(0L);
        coupon.setDiscountAmount(discount);
        coupon.setScopeType("ALL");
        return coupon;
    }
}
