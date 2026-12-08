/*
 * SPDX-License-Identifier: Apache-2.0
 * Original author: Fuzhengwei bugstack.cn @小傅哥
 * Adapted from xfg-wrench 3.0.0 for Food Life Agent Platform.
 */
package com.foodlife.patterns.framework.link.model2.chain;

import com.foodlife.patterns.framework.link.model2.handler.ILogicHandler;

public class BusinessLinkedList<T, D, R> extends LinkedList<ILogicHandler<T, D, R>> implements ILogicHandler<T, D, R> {

    public BusinessLinkedList(String name) {
        super(name);
    }

    @Override
    public R apply(T requestParameter, D dynamicContext) throws Exception {
        Node<ILogicHandler<T, D, R>> current = this.first;
        while (current != null) {
            ILogicHandler<T, D, R> item = current.item;
            R result = item.apply(requestParameter, dynamicContext);
            if (result != null) {
                return result;
            }
            current = current.next;
        }
        return null;
    }
}
