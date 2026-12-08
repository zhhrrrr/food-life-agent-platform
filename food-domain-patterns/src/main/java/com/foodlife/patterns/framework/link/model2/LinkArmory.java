/*
 * SPDX-License-Identifier: Apache-2.0
 * Original author: Fuzhengwei bugstack.cn @小傅哥
 * Adapted from xfg-wrench 3.0.0 for Food Life Agent Platform.
 */
package com.foodlife.patterns.framework.link.model2;

import com.foodlife.patterns.framework.link.model2.chain.BusinessLinkedList;
import com.foodlife.patterns.framework.link.model2.handler.ILogicHandler;

public class LinkArmory<T, D, R> {

    private final BusinessLinkedList<T, D, R> logicLink;

    @SafeVarargs
    public LinkArmory(String linkName, ILogicHandler<T, D, R>... logicHandlers) {
        logicLink = new BusinessLinkedList<>(linkName);
        for (ILogicHandler<T, D, R> logicHandler : logicHandlers) {
            logicLink.add(logicHandler);
        }
    }

    public BusinessLinkedList<T, D, R> getLogicLink() {
        return logicLink;
    }
}
