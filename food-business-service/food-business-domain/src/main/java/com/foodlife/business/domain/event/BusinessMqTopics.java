package com.foodlife.business.domain.event;

public final class BusinessMqTopics {

    public static final String SHOP_REVIEW_TOPIC = "shop_review_topic";


    public static final String REVIEW_CREATED = "review.created";
    public static final String REVIEW_HIDDEN = "review.hidden";
    public static final String SHOP_REVIEW_STATS_CHANGED = "shop.review-stats.changed";

    private BusinessMqTopics() {
    }
}

