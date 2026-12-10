package com.foodlife.business.infrastructure.repository;

import com.baomidou.mybatisplus.core.conditions.query.LambdaQueryWrapper;
import com.baomidou.mybatisplus.core.conditions.update.LambdaUpdateWrapper;
import com.baomidou.mybatisplus.extension.plugins.pagination.Page;
import com.foodlife.business.domain.event.BusinessMqTopics;
import com.foodlife.business.domain.event.IBusinessEventPublisher;
import com.foodlife.business.domain.review.model.ShopReviewEntity;
import com.foodlife.business.domain.review.repository.IShopReviewRepository;
import com.foodlife.business.infrastructure.dao.IBusinessConsumedMessageMapper;
import com.foodlife.business.infrastructure.dao.IShopMapper;
import com.foodlife.business.infrastructure.dao.IShopReviewMapper;
import com.foodlife.business.infrastructure.dao.po.BusinessConsumedMessagePO;
import com.foodlife.business.infrastructure.dao.po.ShopPO;
import com.foodlife.business.infrastructure.dao.po.ShopReviewPO;
import com.foodlife.business.infrastructure.cache.BusinessCacheSupport;
import org.springframework.dao.DuplicateKeyException;
import org.springframework.stereotype.Repository;
import org.springframework.transaction.annotation.Transactional;

import java.util.List;
import java.util.Map;
import java.util.stream.Collectors;

@Repository
public class ShopReviewRepository implements IShopReviewRepository {

    private final IShopReviewMapper shopReviewMapper;
    private final IShopMapper shopMapper;
    private final IBusinessConsumedMessageMapper consumedMessageMapper;
    private final BusinessCacheSupport cacheSupport;
    private final IBusinessEventPublisher businessEventPublisher;

    public ShopReviewRepository(IShopReviewMapper shopReviewMapper,
                                IShopMapper shopMapper,
                                IBusinessConsumedMessageMapper consumedMessageMapper,
                                BusinessCacheSupport cacheSupport,
                                IBusinessEventPublisher businessEventPublisher) {
        this.shopReviewMapper = shopReviewMapper;
        this.shopMapper = shopMapper;
        this.consumedMessageMapper = consumedMessageMapper;
        this.cacheSupport = cacheSupport;
        this.businessEventPublisher = businessEventPublisher;
    }

    @Override
    public boolean existsByOrderIdAndUserId(Long orderId, Long userId) {
        Long count = shopReviewMapper.selectCount(new LambdaQueryWrapper<ShopReviewPO>()
                .eq(ShopReviewPO::getOrderId, orderId)
                .eq(ShopReviewPO::getUserId, userId)
                .eq(ShopReviewPO::getReviewStatus, 1));
        return count != null && count > 0;
    }

    @Override
    public ShopReviewEntity findActiveReviewByOrderIdAndUserId(Long orderId, Long userId) {
        return toEntity(shopReviewMapper.selectOne(new LambdaQueryWrapper<ShopReviewPO>()
                .eq(ShopReviewPO::getOrderId, orderId)
                .eq(ShopReviewPO::getUserId, userId)
                .eq(ShopReviewPO::getReviewStatus, 1)));
    }

    @Override
    @Transactional(rollbackFor = Exception.class)
    public ShopReviewEntity saveReview(ShopReviewEntity review) {
        ShopPO shop = shopMapper.selectById(review.getShopId());
        if (shop == null) {
            throw new IllegalArgumentException("shop not found");
        }
        ShopReviewPO po = toPO(review);
        po.setShopCommentsBefore(shop.getComments());
        po.setShopScoreBefore(shop.getScore());
        try {
            shopReviewMapper.insert(po);
        } catch (DuplicateKeyException e) {
            throw new IllegalArgumentException("order already reviewed", e);
        }
        return toEntity(shopReviewMapper.selectById(po.getId()));
    }

    @Override
    @Transactional(rollbackFor = Exception.class)
    public boolean applyReviewCreatedStats(String reviewNo, String messageId) {
        if (reviewNo == null || reviewNo.trim().isEmpty()) {
            throw new IllegalArgumentException("reviewNo required");
        }
        String idempotentMessageId = messageId == null || messageId.trim().isEmpty()
                ? BusinessMqTopics.REVIEW_CREATED + ":" + reviewNo
                : messageId.trim();
        BusinessConsumedMessagePO consumedMessage = new BusinessConsumedMessagePO();
        consumedMessage.setMessageId(idempotentMessageId);
        consumedMessage.setTopic(BusinessMqTopics.SHOP_REVIEW_TOPIC);
        consumedMessage.setTag(BusinessMqTopics.REVIEW_CREATED);
        consumedMessage.setBizKey(reviewNo);
        consumedMessage.setConsumeStatus("PROCESSING");
        consumedMessage.setCreateTime(java.time.LocalDateTime.now());
        consumedMessage.setUpdateTime(java.time.LocalDateTime.now());
        try {
            consumedMessageMapper.insert(consumedMessage);
        } catch (DuplicateKeyException e) {
            return false;
        }

        ShopReviewPO review = shopReviewMapper.selectOne(new LambdaQueryWrapper<ShopReviewPO>()
                .eq(ShopReviewPO::getReviewNo, reviewNo)
                .eq(ShopReviewPO::getReviewStatus, 1)
                .last("limit 1 for update"));
        if (review == null || statsAlreadyApplied(reviewNo)) {
            markConsumedSuccess(idempotentMessageId);
            return false;
        }
        int updated = shopMapper.increaseReviewStats(review.getShopId(), review.getScore());
        if (updated != 1) {
            markConsumedFailed(idempotentMessageId, "shop not found");
            throw new IllegalArgumentException("shop not found");
        }
        evictShopCache(review.getShopId());
        markConsumedSuccess(idempotentMessageId);
        businessEventPublisher.publish(BusinessMqTopics.SHOP_REVIEW_TOPIC,
                BusinessMqTopics.SHOP_REVIEW_STATS_CHANGED,
                reviewNo,
                Map.of("shopId", review.getShopId()));
        return true;
    }

    @Override
    public ShopReviewEntity findActiveReviewByIdAndUserId(Long reviewId, Long userId) {
        return toEntity(shopReviewMapper.selectOne(new LambdaQueryWrapper<ShopReviewPO>()
                .eq(ShopReviewPO::getId, reviewId)
                .eq(ShopReviewPO::getUserId, userId)
                .eq(ShopReviewPO::getReviewStatus, 1)));
    }

    @Override
    @Transactional(rollbackFor = Exception.class)
    public ShopReviewEntity hideReview(Long reviewId, Long userId) {
        ShopReviewPO review = shopReviewMapper.selectOne(new LambdaQueryWrapper<ShopReviewPO>()
                .eq(ShopReviewPO::getId, reviewId)
                .eq(ShopReviewPO::getUserId, userId)
                .eq(ShopReviewPO::getReviewStatus, 1)
                .last("for update"));
        if (review == null) {
            throw new IllegalArgumentException("review not found");
        }
        int hidden = shopReviewMapper.update(null, new LambdaUpdateWrapper<ShopReviewPO>()
                .set(ShopReviewPO::getReviewStatus, 0)
                .eq(ShopReviewPO::getId, reviewId)
                .eq(ShopReviewPO::getUserId, userId)
                .eq(ShopReviewPO::getReviewStatus, 1));
        if (hidden != 1) {
            throw new IllegalArgumentException("review not found");
        }
        if (statsAlreadyApplied(review.getReviewNo())
                && shopMapper.decreaseReviewStats(review.getShopId(), review.getScore()) != 1) {
            throw new IllegalArgumentException("shop not found");
        }
        evictShopCache(review.getShopId());
        return toEntity(shopReviewMapper.selectById(reviewId));
    }

    private void evictShopCache(Long shopId) {
        cacheSupport.evictShop(shopId);
        cacheSupport.delayedEvictShop(shopId);
    }

    private boolean statsAlreadyApplied(String reviewNo) {
        return consumedMessageMapper.selectCount(new LambdaQueryWrapper<BusinessConsumedMessagePO>()
                .eq(BusinessConsumedMessagePO::getTopic, BusinessMqTopics.SHOP_REVIEW_TOPIC)
                .eq(BusinessConsumedMessagePO::getTag, BusinessMqTopics.REVIEW_CREATED)
                .eq(BusinessConsumedMessagePO::getBizKey, reviewNo)
                .eq(BusinessConsumedMessagePO::getConsumeStatus, "SUCCESS")) > 0;
    }

    @Override
    public List<ShopReviewEntity> listByShopId(Long shopId, Long lastId, Integer limit) {
        return shopReviewMapper.selectPage(new Page<>(1, limit),
                        new LambdaQueryWrapper<ShopReviewPO>()
                                .eq(ShopReviewPO::getShopId, shopId)
                                .eq(ShopReviewPO::getReviewStatus, 1)
                                .lt(lastId != null, ShopReviewPO::getId, lastId)
                                .orderByDesc(ShopReviewPO::getId))
                .getRecords()
                .stream()
                .map(this::toEntity)
                .collect(Collectors.toList());
    }

    @Override
    public List<ShopReviewEntity> listByPackageId(Long packageId, Long lastId, Integer limit) {
        return shopReviewMapper.selectPage(new Page<>(1, limit),
                        new LambdaQueryWrapper<ShopReviewPO>()
                                .eq(ShopReviewPO::getPackageId, packageId)
                                .eq(ShopReviewPO::getReviewStatus, 1)
                                .lt(lastId != null, ShopReviewPO::getId, lastId)
                                .orderByDesc(ShopReviewPO::getId))
                .getRecords()
                .stream()
                .map(this::toEntity)
                .collect(Collectors.toList());
    }

    @Override
    public List<ShopReviewEntity> listByUserId(Long userId, Long lastId, Integer limit) {
        return shopReviewMapper.selectPage(new Page<>(1, limit),
                        new LambdaQueryWrapper<ShopReviewPO>()
                                .eq(ShopReviewPO::getUserId, userId)
                                .eq(ShopReviewPO::getReviewStatus, 1)
                                .lt(lastId != null, ShopReviewPO::getId, lastId)
                                .orderByDesc(ShopReviewPO::getId))
                .getRecords()
                .stream()
                .map(this::toEntity)
                .collect(Collectors.toList());
    }

    private ShopReviewPO toPO(ShopReviewEntity entity) {
        ShopReviewPO po = new ShopReviewPO();
        po.setId(entity.getId());
        po.setReviewNo(entity.getReviewNo());
        po.setUserId(entity.getUserId());
        po.setShopId(entity.getShopId());
        po.setPackageId(entity.getPackageId());
        po.setOrderId(entity.getOrderId());
        po.setOrderNo(entity.getOrderNo());
        po.setScore(entity.getScore());
        po.setContent(entity.getContent());
        po.setImages(entity.getImages());
        po.setReviewStatus(entity.getReviewStatus());
        po.setShopCommentsBefore(entity.getShopCommentsBefore());
        po.setShopScoreBefore(entity.getShopScoreBefore());
        po.setCreateTime(entity.getCreateTime());
        po.setUpdateTime(entity.getUpdateTime());
        return po;
    }

    private void markConsumedSuccess(String messageId) {
        consumedMessageMapper.update(null, new LambdaUpdateWrapper<BusinessConsumedMessagePO>()
                .set(BusinessConsumedMessagePO::getConsumeStatus, "SUCCESS")
                .set(BusinessConsumedMessagePO::getFailReason, null)
                .set(BusinessConsumedMessagePO::getUpdateTime, java.time.LocalDateTime.now())
                .eq(BusinessConsumedMessagePO::getMessageId, messageId));
    }

    private void markConsumedFailed(String messageId, String failReason) {
        consumedMessageMapper.update(null, new LambdaUpdateWrapper<BusinessConsumedMessagePO>()
                .set(BusinessConsumedMessagePO::getConsumeStatus, "FAILED")
                .set(BusinessConsumedMessagePO::getFailReason, failReason)
                .set(BusinessConsumedMessagePO::getUpdateTime, java.time.LocalDateTime.now())
                .eq(BusinessConsumedMessagePO::getMessageId, messageId));
    }

    private ShopReviewEntity toEntity(ShopReviewPO po) {
        if (po == null) {
            return null;
        }
        ShopReviewEntity entity = new ShopReviewEntity();
        entity.setId(po.getId());
        entity.setReviewNo(po.getReviewNo());
        entity.setUserId(po.getUserId());
        entity.setShopId(po.getShopId());
        entity.setPackageId(po.getPackageId());
        entity.setOrderId(po.getOrderId());
        entity.setOrderNo(po.getOrderNo());
        entity.setScore(po.getScore());
        entity.setContent(po.getContent());
        entity.setImages(po.getImages());
        entity.setReviewStatus(po.getReviewStatus());
        entity.setShopCommentsBefore(po.getShopCommentsBefore());
        entity.setShopScoreBefore(po.getShopScoreBefore());
        entity.setCreateTime(po.getCreateTime());
        entity.setUpdateTime(po.getUpdateTime());
        return entity;
    }
}
